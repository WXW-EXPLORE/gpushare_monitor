"""No real writes: every paid request uses a fake API or mocked HTTP opener."""
import copy
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gpushare_monitor import AuthenticationError, ProbeError, load_state, save_state
from one_time_start import (CloudAPI, NoCapacity, SafetyError, StorageFit, hourly_upper_bound,
                           identity, main, notify, refresh_environment, selected_config, step)

BEFORE = datetime.fromisoformat('2030-01-01T07:29:59+08:00')
LIMIT = BEFORE + timedelta(seconds=1)
AFTER = BEFORE + timedelta(seconds=2)


def grant():
    return {'authorization_id': 'test-approval', 'instance_id': 'ITestInstance',
            'machine_id': 'MACH-test', 'gpu_model': '4090-48G', 'gpu_count': 1,
            'allowed_action': 'start_existing_instance_only', 'max_successful_starts': 1,
            'max_total_hourly_price_cny': '3.00', 'not_before': LIMIT.isoformat(),
            'automatic_executor_enabled': True, 'authorization_consumed': False,
            'phase': 'armed', 'start_attempts_used': 0}


def fit_grant():
    return dict(grant(), storage_policy='fit_existing_data_on_start',
                allowed_start_payload_fields=['instanceId', 'skuName', 'actionName', 'tmpQuota'])


def config():
    cfg = json.loads((Path(__file__).resolve().parent.parent /
                      'config.my-instance.example.json').read_text())
    cfg['target'].update(machine_id='MACH-test', gpu_model='4090-48G', gpu_count=1)
    return cfg


def instance(status='stop'):
    return {'instanceId': 'ITestInstance', 'machineId': 'MACH-test',
            'status': status, 'isPending': 0, 'actionStatus': 'success', 'deleted': 0,
            'unit': 1, 'skuName': 'payg', 'payType': 'postpaid', 'price': '2.55',
            'originAmount': '2.550000', 'discount': 85, 'tmpQuota': 250,
            'usedTmpSize': 100 * 1073741824, 'diskUsedRate': 20, 'imageId': 'unchanged-image',
            'skuInfo': json.dumps({'skuName': 'payg', 'payType': 'postpaid',
                                   'payPeriod': 3600, 'price': '2.55'}),
            'lastStopTime': (AFTER - timedelta(hours=1)).isoformat(),
            'machine': {'gpuName': '4090-48G', 'vmType': 'docker',
                        'availTmpQuotaSize': 1000 * 1073741824}}


class FakeAPI:
    def __init__(self):
        self.record = instance()
        self.row = {'machineId': 'MACH-test', 'gpuName': '4090-48G',
                    'gpuNum': 4, 'gpuUsed': 3, 'isOnline': True, 'status': 1,
                    'skuList': [{'skuName': 'payg', 'enable': 1, 'status': 1, 'price': '2.55'}]}
        self.storage_info = {'freeTmpSize': 50, 'tmpStoragePrice': '0.0004'}
        self.reads = 0
        self.starts = []
        self.fits = []
        self.error = None

    def instance(self, instance_id):
        self.reads += 1
        if instance_id != 'ITestInstance':
            raise AssertionError('wrong instance')
        return copy.deepcopy(self.record)

    def market(self):
        self.reads += 1
        return {'status': 0, 'data': {'total': 1, 'list': [copy.deepcopy(self.row)]}}

    def storage(self):
        self.reads += 1
        return dict(self.storage_info)

    def start(self, instance_id, *, storage_fit=None):
        self.starts.append(instance_id)
        if storage_fit is not None:
            self.fits.append(storage_fit)
        if self.error:
            raise self.error


def run_step(api, state=None, now=AFTER, persist=lambda value: None, **kwargs):
    return step(grant() if state is None else state, config(), api, persist,
                clock=lambda: now, **kwargs)


class OneTimeStartTests(unittest.TestCase):
    def test_bound_instance_rejects_another_instance_on_same_machine(self):
        cfg = config()
        current = grant()
        cfg['target']['instance_id'] = current['instance_id']
        self.assertEqual(selected_config(cfg, current), cfg)
        old = dict(current, instance_id='IOldInstance')
        with self.assertRaisesRegex(SafetyError, '实例 ID') as error:
            selected_config(cfg, old)
        self.assertNotIn(old['instance_id'], str(error.exception))
        del cfg['target']['instance_id']
        self.assertEqual(selected_config(cfg, old), cfg)

    def test_switch_keeps_previous_confirmation_and_notice_read_only(self):
        cfg = config()
        cfg['target']['instance_id'] = 'INewInstance'
        for flags in (dict(pending_request=True, dispatch_at=AFTER.isoformat()),
                      dict(authorization_consumed=True, phase='succeeded')):
            with self.subTest(flags=flags):
                previous = dict(grant(), **flags)
                api = FakeAPI()
                api.record['status'] = 'running'
                _, event = step(previous, selected_config(cfg, previous), api,
                                lambda value: None, clock=lambda: AFTER)
                self.assertEqual(event, 'succeeded')
                self.assertEqual(api.starts, [])

    def test_before_and_exact_deadline_never_query_or_start(self):
        for now in (BEFORE, LIMIT):
            api = FakeAPI()
            state, event = run_step(api, now=now)
            self.assertEqual(event, 'waiting_time')
            self.assertEqual((api.reads, api.starts), (0, []))
            self.assertFalse(state['authorization_consumed'])

    def test_stopped_idle_affordable_reserves_durably_before_single_dispatch(self):
        api = FakeAPI()
        saves = []
        def persist(state):
            saves.append(copy.deepcopy(state))
            if len(saves) == 1:
                self.assertTrue(state['pending_request'])
                self.assertEqual(state['phase'], 'dispatching')
                self.assertEqual(api.starts, [])
        state, event = run_step(api, persist=persist)
        self.assertEqual(event, 'verifying')
        self.assertEqual(api.starts, ['ITestInstance'])
        self.assertEqual(state['last_hourly_upper_bound_cny'], '2.650000')
        self.assertEqual(state['start_attempts_used'], 1)
        self.assertGreaterEqual(api.reads, 6)

    def test_running_pending_or_other_non_stopped_status_never_start(self):
        for status in ('running', 'pause', 'start', 'deleted'):
            api = FakeAPI(); api.record['status'] = status
            _, event = run_step(api)
            self.assertEqual(event, 'waiting_stopped')
            self.assertEqual(api.starts, [])
        api = FakeAPI(); api.record['isPending'] = 1
        self.assertEqual(run_step(api)[1], 'waiting_stopped')
        self.assertEqual(api.starts, [])

    def test_busy_offline_or_disabled_sku_never_start(self):
        for mutation in ({'gpuUsed': 4}, {'isOnline': False}):
            api = FakeAPI(); api.row.update(mutation)
            self.assertEqual(run_step(api)[1], 'waiting_capacity')
            self.assertEqual(api.starts, [])
        api = FakeAPI(); api.row['skuList'][0]['enable'] = 0
        self.assertEqual(run_step(api)[1], 'waiting_capacity')
        self.assertEqual(api.starts, [])

    def test_total_price_includes_storage_and_ignores_discounts(self):
        api = FakeAPI(); api.record['discount'] = 1
        api.row['skuList'][0]['price'] = '2.900001'
        self.assertEqual(run_step(api)[1], 'waiting_price')
        self.assertEqual(api.starts, [])
        api.row['skuList'][0]['price'] = '2.90'
        state, event = run_step(api)
        self.assertEqual(state['last_hourly_upper_bound_cny'], '3.000000')
        self.assertEqual(event, 'verifying')

    def test_future_authorization_uses_its_own_explicit_positive_price_limit(self):
        api = FakeAPI(); api.row['skuList'][0]['price'] = '4.00'
        state = grant(); state['max_total_hourly_price_cny'] = '4.25'
        self.assertEqual(run_step(api, state)[1], 'verifying')
        api = FakeAPI(); api.row['skuList'][0]['price'] = '4.00'
        state = grant(); state['max_total_hourly_price_cny'] = '4.05'
        self.assertEqual(run_step(api, state)[1], 'waiting_price')
        self.assertEqual(api.starts, [])
        for bad in ('0', '-1', 'NaN'):
            state = grant(); state['max_total_hourly_price_cny'] = bad
            with self.assertRaises(SafetyError):run_step(FakeAPI(), state)

    def test_missing_invalid_or_non_hourly_prices_fail_closed(self):
        for bad in (None, True, '-1', 'NaN', 'Infinity', 'not-a-number'):
            api = FakeAPI(); api.row['skuList'][0]['price'] = bad
            with self.subTest(bad=bad), self.assertRaises(SafetyError):
                run_step(api)
            self.assertEqual(api.starts, [])
        api = FakeAPI(); api.record['skuInfo'] = {'payPeriod': 86400, 'price': 1}
        with self.assertRaises(SafetyError):run_step(api)
        self.assertEqual(api.starts, [])

    def test_wrong_instance_machine_gpu_count_or_plan_never_start(self):
        for key, value in (('instanceId', 'IOther'), ('machineId', 'MACH-other'),
                           ('unit', 2), ('skuName', 'monthly'), ('payType', 'prepaid'),
                           ('netdisk', {'unverified_extra_storage': True})):
            api = FakeAPI(); api.record[key] = value
            with self.subTest(key=key), self.assertRaises(SafetyError):run_step(api)
            self.assertEqual(api.starts, [])
        api = FakeAPI(); api.record['machine']['gpuName'] = 'another-gpu'
        with self.assertRaises(SafetyError):run_step(api)

    def test_identity_reports_exact_mismatching_fields_without_raw_values(self):
        record = instance()
        record.update(unit='1', skuName='unexpected-private-value', payType='prepaid')
        with self.assertRaises(SafetyError) as caught:
            identity(record, grant())
        self.assertEqual(str(caught.exception),
                         'instance_configuration_does_not_match_authorization: unit, skuName/status, payType')
        self.assertNotIn('unexpected-private-value', str(caught.exception))
        record=instance(); record['skuName']='card_less'
        identity(record,grant())
        record['status']='running'
        with self.assertRaisesRegex(SafetyError,'skuName/status'):
            identity(record,grant())

    def test_no_automatic_tmp_resize_or_start_after_retention_window(self):
        api = FakeAPI(); api.record['machine']['availTmpQuotaSize'] = 0
        self.assertEqual(run_step(api)[1], 'waiting_storage')
        self.assertEqual(api.starts, [])

    def test_storage_wait_explains_idle_gpu_and_space_shortfall_without_start(self):
        api = FakeAPI()
        api.record.update(tmpQuota=300, usedTmpSize=225 * 1073741824 + 536870912)
        api.record['machine']['availTmpQuotaSize'] = 0
        state, event = run_step(api)
        self.assertEqual(event, 'waiting_storage')
        self.assertEqual(state['last_hourly_upper_bound_cny'], '2.670000')
        with patch('one_time_start.send_mail') as mail:
            notify(state, event, 10000)
            notify(state, event, 10040)
        mail.assert_called_once()
        subject, body = mail.call_args.args
        self.assertIn('有空闲 GPU', subject)
        for value in ('1 张', '300 GiB', '还差 24.50 GiB', '本轮未提交开机请求'):
            self.assertIn(value, body)
        self.assertFalse(state['authorization_consumed'])
        self.assertEqual(api.starts, [])
        api.row['gpuUsed'] = 4
        state, event = run_step(api, state)
        self.assertEqual(event, 'waiting_capacity')
        self.assertNotIn('storage_wait_detail', state)

    @patch.dict('os.environ', GPUSHARE_READ_AUTHORIZATION='Bearer test-only')
    def test_console_offer_covers_existing_bytes_and_is_only_sent_with_start(self):
        api = FakeAPI()
        api.record.update(tmpQuota=300, usedTmpSize=225 * 1073741824 + 536870912, skuName='card_less')
        api.record['skuInfo'] = dict(skuName='card_less', payType='postpaid',
                                     payPeriod=3600, price='0.028')
        api.record['machine']['availTmpQuotaSize'] = 0
        api.storage_info['freeTmpSizeByte'] = 50 * 1073741824
        state, event = run_step(api, fit_grant(), allow_write=False)
        self.assertEqual(event, 'eligible_dry_run')
        self.assertEqual(state['start_storage']['requested_gib'], 275)
        self.assertEqual(api.starts, [])
        state, event = run_step(api, fit_grant())
        self.assertEqual(event, 'verifying')
        self.assertEqual(state['last_hourly_upper_bound_cny'], '2.670000')
        self.assertEqual(api.starts, ['ITestInstance'])
        self.assertEqual(len(api.fits), 1)
        with patch('one_time_start.build_opener') as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"status":0}'
            transport = CloudAPI(config())
            transport.start('ITestInstance', storage_fit=api.fits[0])
            with self.assertRaises(SafetyError):
                transport.start('IOther', storage_fit=api.fits[0])
            with self.assertRaises(SafetyError):
                transport.start('ITestInstance', storage_fit={'tmpQuota': 1})
            opener.return_value.open.assert_called_once()
            req = opener.return_value.open.call_args.args[0]
        self.assertEqual(req.method, 'PUT')
        self.assertEqual(req.full_url, 'https://api.gpushare.com/app/api/instance/manage')
        self.assertEqual(json.loads(req.data), dict(instanceId='ITestInstance', skuName='payg',
                                                   actionName='renew', tmpQuota=275))
        api.record.update(status='running', skuName='payg', tmpQuota=275)
        state, event = run_step(api, state)
        self.assertTrue(state['authorization_consumed'])
        self.assertTrue(state['start_storage']['check_ok'])
        with patch('one_time_start.send_mail') as mail:
            notify(state, event, 1000)
        self.assertIn('平台返回 275 GiB', mail.call_args.args[1])

    def test_fit_is_never_used_when_unneeded_unauthorized_expired_or_over_budget(self):
        api = FakeAPI()
        self.assertEqual(run_step(api, fit_grant())[1], 'verifying')
        self.assertEqual(api.fits, [])
        api = FakeAPI()
        api.record['machine']['availTmpQuotaSize'] = 0
        for state in [grant(), dict(fit_grant(), prohibit_storage_quota_retention_changes=True),
                      dict(fit_grant(), allowed_start_payload_fields=['instanceId', 'skuName', 'actionName'])]:
            self.assertEqual(run_step(api, state)[1], 'waiting_storage')
        self.assertEqual(run_step(api, dict(fit_grant(), max_total_hourly_price_cny='2.64'))[1],
                         'waiting_price')
        api.record['machine']['clearTmpTime'] = 259200
        api.record['lastStopTime'] = (AFTER - timedelta(hours=24)).isoformat()
        self.assertEqual(run_step(api, fit_grant())[1], 'waiting_storage')
        api.record['lastStopTime'] = (AFTER - timedelta(hours=72)).isoformat()
        with self.assertRaises(SafetyError):
            run_step(api, fit_grant())
        self.assertEqual(api.starts, [])

    def test_fit_checks_exact_bytes_after_floor_and_rejects_invalid_measurements(self):
        api = FakeAPI()
        gib = 1073741824
        api.record['machine']['availTmpQuotaSize'] = 0
        api.storage_info['freeTmpSize'] = 0
        api.record['usedTmpSize'] = 100 * gib + 1
        self.assertEqual(run_step(api, fit_grant())[1], 'waiting_storage')
        with self.assertRaises(SafetyError):
            StorageFit.read(api.record, api.storage_info).start_quota('ITestInstance')
        for value in (None, 'bad', -1, 'NaN', 0.1, True, 250 * gib + 1):
            api.record['usedTmpSize'] = value
            with self.subTest(value=value), self.assertRaises(SafetyError):
                run_step(api, fit_grant())
        api.record['usedTmpSize'] = 100 * gib
        api.storage_info['freeTmpSizeByte'] = 50 * gib
        with self.assertRaises(SafetyError):
            run_step(api, fit_grant())
        self.assertEqual(api.starts, [])

    def test_new_storage_offer_must_be_stable_across_both_reads(self):
        for change in ('used', 'available', 'restored'):
            api = FakeAPI()
            api.record['machine']['availTmpQuotaSize'] = 0
            original = api.instance
            def changed(iid):
                if api.reads:
                    if change == 'used':
                        api.record['usedTmpSize'] += 1
                    else:
                        api.record['machine']['availTmpQuotaSize'] = (1 if change == 'available' else 200) * 1073741824
                return original(iid)
            api.instance = changed
            self.assertEqual(run_step(api, fit_grant())[1], 'waiting_storage')
            self.assertEqual(api.starts, [])

    def test_unexpected_storage_after_start_warns_and_never_starts_twice(self):
        api = FakeAPI()
        api.record['machine']['availTmpQuotaSize'] = 0
        state, _ = run_step(api, fit_grant())
        api.record.update(status='running', tmpQuota=50)
        state, event = run_step(api, state)
        self.assertTrue(state['authorization_consumed'])
        self.assertFalse(state['start_storage']['check_ok'])
        with patch('one_time_start.send_mail') as mail:
            notify(state, event, 1000)
        self.assertIn('需要核对', mail.call_args.args[0])
        api.record['status'] = 'stop'
        run_step(api, state)
        self.assertEqual(len(api.starts), 1)

    def test_external_start_ends_grant_and_never_restarts_after_shutdown(self):
        api = FakeAPI()
        state = dict(grant(), armed_at=LIMIT.isoformat(), successful_starts=0)
        api.record.update(status='running', lastStartTime=AFTER.isoformat())
        state, event = run_step(api, state)
        self.assertEqual(event, 'external_start')
        self.assertTrue(state['authorization_consumed'])
        self.assertFalse(state['automatic_executor_enabled'])
        self.assertEqual((state['start_attempts_used'], state['successful_starts']), (0, 0))
        with patch('one_time_start.send_mail') as mail:
            notify(state, event, 10000)
            api.record.update(status='stop')
            state, event = run_step(api, state)
            notify(state, event, 100000)
        self.assertEqual(event, 'external_start')
        mail.assert_called_once()
        self.assertIn('其他途径开机', mail.call_args.args[0])
        self.assertIn('07:30:01', mail.call_args.args[1])
        self.assertEqual((api.reads, api.starts), (1, []))

    def test_external_start_between_two_checks_prevents_dispatch(self):
        api = FakeAPI()
        original = api.market
        def market():
            api.record.update(status='running', lastStartTime=AFTER.isoformat())
            return original()
        api.market = market
        state, event = run_step(api, dict(grant(), armed_at=LIMIT.isoformat()))
        self.assertEqual(event, 'external_start')
        self.assertTrue(state['authorization_consumed'])
        self.assertNotIn('last_hourly_upper_bound_cny', state)
        self.assertEqual(api.starts, [])

    def test_pending_preexisting_or_unconfirmed_run_does_not_end_grant(self):
        for changes in ({'lastStartTime': BEFORE.isoformat()}, {'isPending': 1},
                        {'actionStatus': 'pending'}, {'lastStartTime': None},
                        {'lastStartTime': (AFTER + timedelta(hours=1)).isoformat()}):
            with self.subTest(changes=changes):
                api = FakeAPI()
                api.record.update(status='running', lastStartTime=AFTER.isoformat())
                api.record.update(changes)
                state, event = run_step(api, dict(grant(), armed_at=LIMIT.isoformat()))
                self.assertEqual(event, 'waiting_stopped')
                self.assertFalse(state['authorization_consumed'])
                self.assertEqual(api.starts, [])

    def test_machine_specific_retention_is_only_read_not_modified(self):
        api=FakeAPI()
        api.record['machine']['clearTmpTime']=259200
        api.record['lastStopTime']=(AFTER-timedelta(hours=27)).isoformat()
        self.assertEqual(run_step(api)[1],'verifying')
        self.assertEqual(api.record['tmpQuota'],250)
        self.assertEqual(api.record['machine']['clearTmpTime'],259200)
        api=FakeAPI()
        api.record['machine']['clearTmpTime']=259200
        api.record['lastStopTime']=(AFTER-timedelta(hours=73)).isoformat()
        with self.assertRaises(SafetyError):run_step(api)
        self.assertEqual(api.starts,[])
        api=FakeAPI();api.record['tmpQuota']=300
        state,event=run_step(api)
        self.assertEqual(event,'verifying')
        self.assertEqual(state['last_hourly_upper_bound_cny'],'2.670000')
        self.assertEqual(api.record['tmpQuota'],300)
        api = FakeAPI(); api.record['lastStopTime'] = (AFTER - timedelta(days=2)).isoformat()
        with self.assertRaises(SafetyError):run_step(api)
        self.assertEqual(api.starts, [])

    def test_final_price_and_state_are_checked_again(self):
        api = FakeAPI()
        original = api.instance
        calls = []
        def instance_changes(iid):
            calls.append(iid)
            if len(calls) == 2:api.record['status'] = 'running'
            return original(iid)
        api.instance = instance_changes
        self.assertEqual(run_step(api)[1], 'waiting_stopped')
        self.assertEqual(api.starts, [])
        api = FakeAPI(); original_market = api.market
        calls = []
        def price_changes():
            calls.append(1)
            if len(calls) == 2:api.row['skuList'][0]['price'] = '3'
            return original_market()
        api.market = price_changes
        self.assertEqual(run_step(api)[1], 'waiting_price')
        self.assertEqual(api.starts, [])

    def test_clock_rollback_stale_preflight_or_revoked_consent_never_dispatch(self):
        api = FakeAPI()
        times = iter((AFTER, AFTER, BEFORE))
        self.assertEqual(step(grant(), config(), api, lambda x: None,
                              clock=lambda: next(times))[1], 'waiting_time')
        self.assertEqual(api.starts, [])
        api = FakeAPI(); ticks = iter((0, 16))
        with self.assertRaises(SafetyError):run_step(api, monotonic=lambda: next(ticks))
        self.assertEqual(api.starts, [])
        api = FakeAPI()
        with self.assertRaises(SafetyError):
            run_step(api, before_dispatch=lambda: (_ for _ in ()).throw(SafetyError('revoked')))
        self.assertEqual(api.starts, [])

    def test_paused_monitor_and_dry_run_cannot_start(self):
        api = FakeAPI()
        self.assertEqual(run_step(api, paused=True)[1], 'waiting_monitor_resume')
        self.assertEqual(api.reads, 0)
        self.assertEqual(run_step(api, allow_write=False)[1], 'eligible_dry_run')
        self.assertEqual(api.starts, [])

    def test_reservation_disk_failure_prevents_paid_request(self):
        api = FakeAPI()
        with self.assertRaises(OSError):
            run_step(api, persist=lambda x: (_ for _ in ()).throw(OSError('disk failure')))
        self.assertEqual(api.starts, [])

    def test_unknown_outcome_and_process_restart_never_resend(self):
        api = FakeAPI(); api.error = TimeoutError()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'grant.json'
            state, event = run_step(api, persist=lambda s: save_state(path, s))
            self.assertEqual(event, 'request_outcome_uncertain')
            self.assertTrue(load_state(path)['pending_request'])
            restarted = load_state(path)
            run_step(api, state=restarted, now=AFTER + timedelta(seconds=30))
            self.assertEqual(len(api.starts), 1)
            result, event = run_step(api, state=restarted, now=AFTER + timedelta(seconds=601))
            self.assertEqual(event, 'blocked_uncertain')
            self.assertFalse(result['automatic_executor_enabled'])
            self.assertEqual(len(api.starts), 1)

    def test_success_consumes_authorization_even_if_instance_is_stopped_later(self):
        api = FakeAPI()
        state, _ = run_step(api)
        api.record['status'] = 'running'
        state, event = run_step(api, state=state)
        self.assertEqual(event, 'succeeded')
        self.assertTrue(state['authorization_consumed'])
        self.assertFalse(state['automatic_executor_enabled'])
        self.assertFalse(state['pending_request'])
        api.record['status'] = 'stop'
        reads = api.reads
        run_step(api, state=state)
        self.assertEqual(api.reads, reads)
        self.assertEqual(len(api.starts), 1)

    def test_only_definitive_no_capacity_rejection_releases_pending_reservation(self):
        api = FakeAPI(); api.error = NoCapacity()
        state, event = run_step(api)
        self.assertEqual(event, 'waiting_capacity')
        self.assertFalse(state['pending_request'])
        self.assertFalse(state['authorization_consumed'])
        api.error = None
        state, _ = run_step(api, state=state)
        self.assertEqual(len(api.starts), 2)
        self.assertTrue(state['pending_request'])

    def test_stopped_cardless_instance_can_only_resume_as_gpu_payg(self):
        api=FakeAPI()
        api.record['skuName']='card_less'
        api.record['originAmount']='0.056'
        api.record['skuInfo']=json.dumps({'skuName':'card_less','payType':'postpaid',
                                        'payPeriod':3600,'price':'0.028'})
        state,event=run_step(api)
        self.assertEqual(event,'verifying')
        self.assertEqual(api.starts,['ITestInstance'])
        self.assertEqual(state['last_hourly_upper_bound_cny'],'2.650000')
        # A running no-card instance is not a stopped GPU instance and may not be changed.
        api=FakeAPI();api.record.update(skuName='card_less',status='running')
        with self.assertRaises(SafetyError):run_step(api)
        self.assertEqual(api.starts,[])

    def test_cardless_resume_still_requires_capacity_and_gpu_rate_under_cap(self):
        api=FakeAPI()
        api.record['skuName']='card_less'
        api.record['price']='0.028'
        api.record['originAmount']='0.028'
        api.record['skuInfo']=json.dumps({'skuName':'card_less','payType':'postpaid',
                                        'payPeriod':3600,'price':'0.028'})
        api.row['skuList'][0]['price']='3.10'
        self.assertEqual(run_step(api)[1],'waiting_price')
        self.assertEqual(api.starts,[])
        api.row['gpuUsed']=4
        self.assertEqual(run_step(api)[1],'waiting_capacity')
        self.assertEqual(api.starts,[])

    @patch.dict('os.environ', GPUSHARE_READ_AUTHORIZATION='Bearer test-only')
    def test_transport_can_only_send_single_instance_payg_start(self):
        api = CloudAPI(config())
        captured = []
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self,limit):return b'{"status":0,"data":{"success":["ITestInstance"]}}'
        def opened(request, timeout):
            captured.append(request)
            return Response()
        with patch('one_time_start.build_opener') as opener:
            opener.return_value.open.side_effect = opened
            api.start('ITestInstance')
            for invalid in ('ITest,IOther', 'ITest\n', '', 'https://other'):
                with self.assertRaises(SafetyError):api.start(invalid)
            with self.assertRaises(TypeError):api.start('ITestInstance',tmp_quota=250)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].full_url, 'https://api.gpushare.com/app/api/instance/manage')
        self.assertEqual(captured[0].method, 'PUT')
        self.assertEqual(json.loads(captured[0].data), {
            'instanceId': 'ITestInstance', 'skuName': 'payg', 'actionName': 'renew'})
        self.assertNotIn('tmpQuota',json.loads(captured[0].data))
        with self.assertRaises(SafetyError):api.read('/app/api/instance/stop')

    def test_lost_post_dispatch_save_never_overwrites_durable_reservation(self):
        api = FakeAPI(); api.error = TimeoutError()
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            save_state(p / 'grant.json', grant())
            save_state(p / 'config.json', config())
            save_state(p / 'monitor.json', {'paused': False})
            env = p / '.env'; env.write_text('SMTP_HOST=example.test\n'); env.chmod(0o600)
            writes = []
            def flaky_save(path, value):
                writes.append(1)
                if len(writes) == 2:raise OSError('post-dispatch disk error')
                save_state(path, value)
            with patch('one_time_start.CloudAPI', return_value=api), \
                 patch('one_time_start.utcnow', return_value=AFTER), \
                 patch('one_time_start.save_state', side_effect=flaky_save), \
                 patch('one_time_start.notify'), \
                 patch('one_time_start.time.sleep', side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    main(['--grant',str(p/'grant.json'),'--config',str(p/'config.json'),
                          '--monitor-state',str(p/'monitor.json'),'--env-file',str(env)])
            self.assertTrue(load_state(p/'grant.json')['pending_request'])
            self.assertEqual(len(api.starts),1)

    def test_success_is_consumed_before_email_even_if_smtp_fails(self):
        api = FakeAPI()
        state, _ = run_step(api)
        api.record['status'] = 'running'
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            save_state(p/'grant.json', state)
            save_state(p/'config.json', config())
            save_state(p/'monitor.json', {'paused': False})
            env=p/'.env';env.write_text('SMTP_HOST=example.test\n');env.chmod(0o600)
            def failing_mail(current, event, now):
                self.assertEqual(event,'succeeded')
                self.assertTrue(load_state(p/'grant.json')['authorization_consumed'])
                raise OSError('SMTP failed')
            with patch('one_time_start.CloudAPI',return_value=api), \
                 patch('one_time_start.utcnow',return_value=AFTER), \
                 patch('one_time_start.notify',side_effect=failing_mail), \
                 patch('one_time_start.time.sleep',side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    main(['--grant',str(p/'grant.json'),'--config',str(p/'config.json'),
                          '--monitor-state',str(p/'monitor.json'),'--env-file',str(env)])
            final=load_state(p/'grant.json')
            self.assertTrue(final['authorization_consumed'])
            self.assertFalse(final['automatic_executor_enabled'])
            self.assertEqual(len(api.starts),1)

    def test_success_notice_retries_after_restart_without_any_further_cloud_calls(self):
        api = FakeAPI()
        state = grant()
        state.update(phase='succeeded', authorization_consumed=True,
                     automatic_executor_enabled=False, successful_starts=1,
                     pending_request=False)
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            save_state(p/'grant.json', state)
            save_state(p/'config.json', config())
            save_state(p/'monitor.json', {'paused': False})
            env=p/'.env'; env.write_text('SMTP_HOST=example.test\n'); env.chmod(0o600)
            def sent(subject, body):
                stored=load_state(p/'grant.json')
                self.assertTrue(stored['authorization_consumed'])
                self.assertFalse(stored['automatic_executor_enabled'])
                self.assertIn('授权已失效', subject)
            with patch('one_time_start.CloudAPI', return_value=api), \
                 patch('one_time_start.send_mail', side_effect=sent) as mail:
                args=['--grant',str(p/'grant.json'),'--config',str(p/'config.json'),
                      '--monitor-state',str(p/'monitor.json'),'--env-file',str(env)]
                self.assertEqual(main(args),0)
                self.assertEqual(main(args),0)
                self.assertEqual(mail.call_count,1)
            self.assertEqual((api.reads, api.starts),(0, []))
            self.assertEqual(load_state(p/'grant.json')['last_notice'], 'succeeded')


if __name__ == '__main__':
    unittest.main()

"""Independent machine notifications, legacy migration and shared control."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from gpushare_monitor import (
    AuthenticationError, ProbeError, cycle, cycle_many, health_mail_if_needed,
    load_state, main, save_state, target_configs, target_signature, validate,
)
from update_token import KEY, update


def config():
    return json.loads((Path(__file__).resolve().parent.parent /
                       'config.two-machines.example.json').read_text())


def response(source, free=1):
    model = parse_qs(urlsplit(source['url']).query)['gpuName'][0]
    target = next(c['target'] for c in target_configs(config())
                  if c['target']['gpu_model'] == model)
    return {'status': 0, 'data': {'total': 1, 'list': [{
        'machineId': target['machine_id'], 'gpuName': model,
        'gpuNum': 8, 'gpuUsed': 8 - free, 'status': 1, 'isOnline': True,
        'regionName': 'test-region', 'skuList': [
            {'skuName': 'payg', 'status': 1, 'enable': 1}],
    }]}}


class InstanceAlertTests(unittest.TestCase):
    def setUp(self):
        self.cfg = target_configs(config())[0]
        self.cfg['target']['instance_id'] = 'ITestInstance'
        self.cfg['source']['headers'] = {'Authorization': 'env:TEST_READ_TOKEN'}
        self.instance = {
            'instanceId': 'ITestInstance', 'machineId': self.cfg['target']['machine_id'],
            'machine': {'gpuName': self.cfg['target']['gpu_model']}, 'deleted': 0,
            'status': 'stop', 'isPending': 0, 'actionStatus': 'success',
        }
        self.payload = {'status': 0, 'data': {'total': 1, 'list': [self.instance]}}
        fetch = patch('gpushare_monitor.fetch_one_json', return_value=self.payload)
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)
        self.sent = []
        self.state = {}

    def scan(self, free=1, now=None):
        self.state, message = cycle(self.cfg, self.state, probe=lambda s: response(s, free),
                                    notify=lambda *args: self.sent.append(args), now=now)
        return message

    def test_recent_shutdown_suppresses_same_card_past_window_and_restart(self):
        self.instance.update(unit=1, lastStopTime='2026-01-01T16:00:00.000Z')
        self.scan(0)
        self.scan(0)
        self.assertIn('own GPU release', self.scan(now='2026-01-02T00:01:30+08:00'))
        self.assertEqual(self.state['free_gpus'], 1)
        self.assertNotIn('last_alert', self.state)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            save_state(path, self.state)
            self.state = load_state(path)
        self.assertIn('own GPU release', self.scan(now='2026-01-02T00:06:00+08:00'))
        self.assertFalse(self.sent)
        self.scan(2, now='2026-01-02T00:06:30+08:00')
        self.scan(2, now='2026-01-02T00:07:00+08:00')
        self.assertEqual(len(self.sent), 1)

    def test_two_empty_scans_rearm_even_inside_same_shutdown_window(self):
        self.instance.update(unit=1, lastStopTime='2026-01-01T00:00:00Z')
        self.scan(now='2026-01-01T00:00:10Z')
        self.scan(0, now='2026-01-01T00:00:45Z')
        self.scan(0, now='2026-01-01T00:01:20Z')
        self.assertFalse(self.sent)
        self.scan(now='2026-01-01T00:01:55Z')
        self.scan(now='2026-01-01T00:02:30Z')
        self.assertEqual(len(self.sent), 1)

    def test_not_listed_and_temporary_probe_failure_do_not_fake_new_supply(self):
        self.instance.update(unit=1, lastStopTime='2026-01-01T00:00:00Z',
                             serverTime='2026-01-01T00:00:10Z')
        def missing(state):
            return cycle(self.cfg, state, probe=lambda s: {'data': {'list': [], 'total': 0},
                                                          'status': 0},
                         notify=lambda *a: self.fail('no stock'))[0]
        self.scan()
        self.state = missing(self.state)
        self.fetch.side_effect = ProbeError('timeout')
        self.scan()
        self.fetch.side_effect = None
        self.scan()
        self.assertFalse(self.sent)
        self.state = missing(missing(self.state))
        self.scan()
        self.assertEqual(len(self.sent), 1)

    def test_already_free_cards_and_delayed_own_release_are_not_new_supply(self):
        self.instance.update(unit=1, status='running')
        self.scan(1)
        self.instance.update(status='stop', isPending=1)
        self.scan(1)
        self.instance.update(isPending=0, lastStopTime='2026-01-01T00:00:00Z')
        self.scan(1, now='2026-01-01T00:00:05Z')
        self.scan(2, now='2026-01-01T00:00:40Z')
        self.assertFalse(self.sent)
        self.scan(3, now='2026-01-01T00:01:15Z')
        self.assertEqual(len(self.sent), 1)

    def test_immediate_extra_card_and_old_shutdown_do_not_block_mail(self):
        self.instance.update(unit=1, lastStopTime='2026-01-01T00:00:00Z')
        self.scan(2, now='2026-01-01T00:00:40Z')
        self.assertEqual(len(self.sent), 1)
        self.state = {}
        self.scan(1, now='2026-01-01T00:03:01Z')
        self.assertEqual(len(self.sent), 2)

    def test_later_stock_drop_lowers_the_suppression_threshold(self):
        self.instance.update(unit=1, status='running')
        self.scan(1)
        self.instance.update(status='stop', lastStopTime='2026-01-01T00:00:00Z')
        self.scan(2, now='2026-01-01T00:00:15Z')
        self.scan(1, now='2026-01-01T00:06:15Z')
        self.assertFalse(self.sent)
        self.scan(2, now='2026-01-01T00:06:50Z')
        self.assertEqual(len(self.sent), 1)

    def test_invalid_release_metadata_does_not_send_or_expose_response(self):
        self.instance.update(lastStopTime='2026-01-01T00:00:00Z', unit=0)
        self.scan(now='2026-01-01T00:00:15Z')
        self.assertEqual(self.state['last_status'], 'unknown')
        self.instance.update(lastStopTime='private-server-detail', unit=1)
        self.assertNotIn('private-server-detail', self.scan())
        self.assertEqual(self.state['last_status'], 'unknown')
        self.assertFalse(self.sent)

    def test_relisting_while_running_suppressed_then_shutdown_alerts_once(self):
        validate(self.cfg)
        self.scan(0)
        self.scan(0)
        self.fetch.assert_not_called()
        self.instance['status'] = 'running'
        self.assertIn('suppressed', self.scan())
        self.fetch.assert_called_once_with({
            'url': 'https://api.gpushare.com/app/api/instance/list?pn=1&ps=10&keyword=ITestInstance',
            'method': 'GET', 'headers': self.cfg['source']['headers'],
        })
        self.assertEqual(self.state['free_gpus'], 1)
        self.assertEqual(self.state['instance_status'], 'running')
        self.scan(0)
        self.scan(0)
        self.scan()
        self.instance.update(status='stop', isPending=1)
        self.scan()
        self.assertEqual(self.sent, [])
        self.instance['isPending'] = 0
        self.scan()
        self.scan()
        self.assertEqual(len(self.sent), 1)

    def test_enabling_filter_preserves_alert_until_observed_running(self):
        unbound = config()
        self.state, _ = cycle(unbound, {}, probe=response, notify=lambda *a: self.sent.append(a))
        self.fetch.assert_not_called()
        self.scan()
        self.instance['status'] = 'running'
        self.scan()
        self.scan()
        self.assertEqual(len(self.sent), 1)
        self.instance['status'] = 'stop'
        self.scan()
        self.scan()
        self.assertEqual(len(self.sent), 2)

    def test_pending_and_ambiguous_instances_never_send(self):
        for change in [dict(isPending=1), dict(status='starting'), dict(status='stopping'),
                       dict(actionStatus='pending')]:
            with self.subTest(change=change):
                self.payload['data']['list'] = [dict(self.instance, **change)]
                self.assertIn('suppressed', self.scan())
                self.assertEqual(self.state['errors'], 0)
        for rows in ([], [self.instance, self.instance], [dict(self.instance, deleted=1)],
                     [dict(self.instance, instanceId='IOther')], [dict(self.instance, machine={})],
                     [dict(self.instance, machineId='other')], [dict(self.instance, isPending=None)],
                     [dict(self.instance, status='unknown')], [dict(self.instance, actionStatus=None)]):
            with self.subTest(rows=rows):
                self.payload['data'] = {'list': rows, 'total': len(rows)}
                self.scan()
                self.assertEqual(self.state['last_status'], 'unknown')
                self.assertNotIn('instance_status', self.state)
        self.payload['data'] = {'list': [self.instance], 'total': 2}
        self.scan()
        self.assertEqual(self.state['last_status'], 'unknown')
        self.assertEqual(self.sent, [])

    def test_instance_auth_failure_only_sends_health_alert_then_retries(self):
        self.payload.update(status=20013, message='private-server-detail')
        for now in (100000, 100001):
            self.assertNotIn('private-server-detail', self.scan())
            self.assertEqual(self.state['last_status'], 'auth_failed')
            health_mail_if_needed(self.state, notify=lambda *a: self.sent.append(a), now=now)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('Token', self.sent[0][0])
        self.payload['status'] = 0
        self.scan()
        self.assertEqual(len(self.sent), 2)
        self.assertIn('4090-48G', self.sent[-1][0])

    def test_pause_and_other_targets_are_independent(self):
        cfg = config()
        cfg['target'] = self.cfg['target']
        self.instance['status'] = 'running'
        notify = lambda *args: self.sent.append(args)
        cycle_many(cfg, {'paused': True}, probe=response, notify=notify)
        self.fetch.assert_not_called()
        cycle_many(cfg, {}, probe=response, notify=notify)
        self.fetch.assert_called_once()
        self.assertEqual(len(self.sent), 1)
        self.assertIn('A6000-48G', self.sent[0][0])

    def test_instance_requires_machine_mode_and_valid_id(self):
        for value in (None, 1, '', 'I123&other=1', 'MACH123'):
            self.cfg['target']['instance_id'] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate(self.cfg)
        self.cfg['target'].update(instance_id='ITestInstance', match_mode='gpu_model')
        with self.assertRaises(ValueError):
            validate(self.cfg)


class MultiTargetTests(unittest.TestCase):
    def test_expansion_preserves_primary_query_and_uses_matching_gpu_filter(self):
        cfg = config()
        original = copy.deepcopy(cfg)
        validate(cfg)
        targets = target_configs(cfg)
        self.assertEqual(cfg, original)
        self.assertEqual(len(targets), 2)
        self.assertEqual(targets[0]['source'], cfg['source'])
        self.assertEqual(targets[0]['target'], cfg['target'])
        for item in targets:
            self.assertEqual(parse_qs(urlsplit(item['source']['url']).query)['gpuName'],
                             [item['target']['gpu_model']])
            self.assertEqual(item['source']['method'], 'GET')
            self.assertNotIn('additional_targets', item)

    def test_duplicate_and_invalid_additional_targets_fail_validation(self):
        cfg = config()
        cfg['additional_targets'] = [copy.deepcopy(cfg['target'])]
        with self.assertRaises(ValueError):
            validate(cfg)
        for extra in (None, {}, ['invalid-target'], [{'gpu_model': 'A6000-48G'}]):
            cfg = config()
            cfg['additional_targets'] = extra
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate(cfg)
        cfg = config()
        cfg['source']['method'] = 'POST'
        with self.assertRaises(ValueError):
            validate(cfg)

    def test_independent_dedup_and_relisting_survive_disk_roundtrip(self):
        cfg = config()
        messages = []
        notify = lambda *args: messages.append(args)
        state, _ = cycle_many(cfg, {}, probe=response, notify=notify)
        self.assertEqual(len(messages), 2)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            save_state(path, state)
            state = load_state(path)
        state, _ = cycle_many(cfg, state, probe=response, notify=notify)
        self.assertEqual(len(messages), 2)
        def first_full(source):
            return response(source, 0 if '4090-48G' in source['url'] else 1)
        for _ in range(2):
            state, _ = cycle_many(cfg, state, probe=first_full, notify=notify)
        state, _ = cycle_many(cfg, state, probe=response, notify=notify)
        self.assertEqual(len(messages), 3)
        self.assertIn('4090-48G', messages[-1][0])
        self.assertEqual(state['free_gpus'], 2)

    def test_migration_does_not_renotify_original_machine_or_reset_mail_cursor(self):
        cfg = config()
        primary = target_configs(cfg)[0]
        old, _ = cycle(primary, {}, probe=response, notify=lambda *args: None)
        old.update(paused=False, imap_last_uid=41, imap_uidvalidity='1',
                   used_control_tokens=['old-command-hash'])
        sent = []
        state, _ = cycle_many(cfg, old, probe=response, notify=lambda *args: sent.append(args))
        self.assertEqual(len(sent), 1)
        self.assertIn('A6000-48G', sent[0][0])
        for key in ('paused', 'imap_last_uid', 'imap_uidvalidity', 'used_control_tokens'):
            self.assertEqual(state[key], old[key])
        self.assertTrue(state['target_states'][target_signature(primary)]['alerted'])
        self.assertNotIn('signature', state)

    def test_failed_query_does_not_skip_or_renotify_the_other_machine(self):
        def one_failure(source):
            if '4090-48G' in source['url']:
                raise ProbeError('temporary network failure')
            return response(source)
        sent = []
        state, _ = cycle_many(config(), {}, probe=one_failure,
                              notify=lambda *args: sent.append(args))
        self.assertEqual(state['last_status'], 'unknown')
        self.assertEqual(len(sent), 1)
        self.assertIn('A6000-48G', sent[0][0])
        state, _ = cycle_many(config(), state, probe=response,
                              notify=lambda *args: sent.append(args))
        self.assertEqual(len(sent), 2)
        self.assertIn('4090-48G', sent[-1][0])
        self.assertEqual(state['errors'], 0)

    def test_failed_mail_retries_only_that_machine(self):
        sent = []
        def first_mail_fails(subject, body):
            if '4090-48G' in subject:
                raise OSError('smtp failure')
            sent.append((subject, body))
        state, _ = cycle_many(config(), {}, probe=response, notify=first_mail_fails)
        self.assertEqual(state['last_status'], 'notification_failed')
        self.assertEqual(len(sent), 1)
        state, _ = cycle_many(config(), state, probe=response,
                              notify=lambda *args: sent.append(args))
        self.assertEqual(len(sent), 2)
        self.assertIn('4090-48G', sent[-1][0])

    def test_authentication_alert_is_shared_even_if_other_query_succeeds(self):
        def one_auth_failure(source):
            if '4090-48G' in source['url']:
                raise AuthenticationError('rejected')
            return response(source, 0)
        sent = []
        state = {}
        for now in (100000, 100001):
            state, _ = cycle_many(config(), state, probe=one_auth_failure,
                                  notify=lambda *args: self.fail('no inventory is available'))
            health_mail_if_needed(state, notify=lambda *args: sent.append(args), now=now)
        self.assertEqual(len(sent), 1)
        self.assertEqual(state['last_status'], 'auth_failed')
        state, _ = cycle_many(config(), state, probe=lambda s: response(s, 0))
        self.assertFalse(state['auth_failure_alerted'])
        state, _ = cycle_many(config(), state, probe=one_auth_failure)
        health_mail_if_needed(state, notify=lambda *args: sent.append(args), now=100002)
        self.assertEqual(len(sent), 2)

    def test_pause_prevents_all_inventory_queries(self):
        original = {'paused': True, 'imap_last_uid': 42,
                    'target_states': {'old': {'alerted': True}}}
        result, message = cycle_many(config(), original,
            probe=lambda *args: self.fail('paused inventory query'),
            notify=lambda *args: self.fail('paused notification'))
        self.assertTrue(message.startswith('PAUSED'))
        self.assertEqual(result, original)

    def test_check_command_checks_both_without_state_or_notifications(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg_path = Path(folder) / 'config.json'
            cfg_path.write_text(json.dumps(config()))
            state_path = Path(folder) / 'state.json'
            with patch('gpushare_monitor.fetch_json', side_effect=response) as probe:
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = main(['check', '--config', str(cfg_path), '--state', str(state_path)])
            self.assertEqual(code, 0)
            self.assertEqual(probe.call_count, 2)
            self.assertIn('4090-48G', output.getvalue())
            self.assertIn('A6000-48G', output.getvalue())
            self.assertFalse(state_path.exists())

    def test_token_update_verifies_both_before_replacing_local_value(self):
        with tempfile.TemporaryDirectory() as folder:
            env_path = Path(folder) / '.env'
            original = KEY + '="Bearer old-dummy"\n'
            env_path.write_text(original)
            cfg = config()
            cfg['source']['headers'] = {'Authorization': 'env:' + KEY}
            cfg_path = Path(folder) / 'config.json'
            cfg_path.write_text(json.dumps(cfg))
            def second_rejects(source):
                if 'A6000-48G' in source['url']:
                    raise AuthenticationError('rejected')
                return response(source)
            with patch.dict(os.environ, {KEY: 'Bearer existing-dummy'}):
                with patch('update_token.fetch_json', side_effect=second_rejects) as probe:
                    with self.assertRaises(AuthenticationError):
                        update(env_path, cfg_path, 'new-dummy')
                    self.assertEqual(probe.call_count, 2)
                self.assertEqual(env_path.read_text(), original)
                self.assertEqual(os.environ[KEY], 'Bearer existing-dummy')


if __name__ == '__main__':
    unittest.main()

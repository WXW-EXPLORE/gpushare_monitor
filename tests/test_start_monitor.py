"""Future-task configuration tests; no real systemctl, mail or cloud calls."""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

import start_monitor as cli
from gpushare_monitor import AuthenticationError, load_state, save_state
from one_time_start import SafetyError, permits_fit, wait_for_next_check

NOW = datetime(2030, 1, 1, 11, 0, tzinfo=timezone.utc)


def plan():
    return {'instance_id': 'ITestInstance', 'machine_id': 'MACHTestMachine',
            'gpu_model': '4090-48G', 'gpu_count': 1,
            'not_before': (NOW + timedelta(hours=1)).isoformat(),
            'max_total_hourly_price_cny': '3.00'}


class StartMonitorTests(unittest.TestCase):
    def test_beijing_time_and_now_are_unambiguous(self):
        self.assertEqual(cli.parse_start('2030-01-02 07:30', NOW), '2030-01-01T23:30:00+00:00')
        self.assertEqual(cli.parse_start('2030-01-02 07:30:05', NOW), '2030-01-01T23:30:05+00:00')
        self.assertEqual(cli.parse_start('now', NOW), NOW.isoformat(timespec='seconds'))
        for bad in ('07:30', '01/02 07:30', '2030-02-30 07:30', '2030-01-01 18:00',
                    '2030-01-02T07:30+08:00', '2030-01-02 7:30'):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                cli.parse_start(bad, NOW)

    def test_plans_cannot_enable_other_cloud_operations(self):
        for field, value in (('tmpQuota', 300), ('clearTmpTime', 999999),
                             ('advanced_start', {'enabled': True}), ('actionName', 'stop')):
            candidate = plan(); candidate[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                cli.validate_plan(candidate)
        for price in ('0', '-1', 'NaN', 'Infinity', True, ''):
            candidate = plan(); candidate['max_total_hourly_price_cny'] = price
            with self.subTest(price=price), self.assertRaises((ValueError, SafetyError)):
                cli.validate_plan(candidate)
        candidate = plan(); candidate['max_total_hourly_price_cny'] = '4.25'
        self.assertEqual(cli.validate_plan(candidate), candidate)

    def test_new_approval_is_single_success_and_does_not_mutate_old(self):
        old = {'authorization_sequence': 3, 'authorization_id': 'previous',
               'successful_starts': 1, 'pending_request': False, 'authorization_consumed': True}
        before = copy.deepcopy(old)
        new = cli.build_grant(plan(), old, NOW)
        self.assertEqual(old, before)
        self.assertEqual(new['authorization_sequence'], 4)
        self.assertNotEqual(new['authorization_id'], 'previous')
        self.assertEqual((new['successful_starts'], new['start_attempts_used']), (0, 0))
        self.assertEqual(new['max_successful_starts'], 1)
        self.assertTrue(new['prohibit_storage_quota_retention_changes'])
        self.assertEqual(new['allowed_start_payload_fields'], ['instanceId', 'skuName', 'actionName'])

    def test_active_approval_is_preserved_and_pending_cannot_be_replaced(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'grant.json'
            previous = cli.build_grant(plan(), {'authorization_sequence': 2}, NOW)
            save_state(path, previous)
            original = path.read_bytes()
            with self.assertRaises(ValueError):
                cli.replace_grant(plan(), grant_path=path)
            self.assertEqual(path.read_bytes(), original)
            previous['pending_request'] = True
            save_state(path, previous)
            with self.assertRaises(ValueError):
                cli.replace_grant(plan(), replace=True, grant_path=path)
            self.assertEqual(load_state(path), previous)

    def test_only_new_start_confirmation_allows_platform_offer(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'grant.json'
            old = cli.build_grant(plan(), now=NOW)
            old.update(authorization_consumed=True, automatic_executor_enabled=False)
            save_state(path, old)
            replace_grant = cli.replace_grant
            def save_new(*args, **kwargs):
                return replace_grant(*args, grant_path=path, **kwargs)
            with patch.object(cli, 'GRANT', path), patch('start_monitor.refresh_environment'), \
                 patch('start_monitor.selected_config'), patch('start_monitor.CloudAPI'), \
                 patch('start_monitor.identity'), patch('start_monitor.systemctl') as service, \
                 patch('start_monitor.replace_grant', side_effect=save_new), \
                 patch('builtins.input', side_effect=['', 'START']), patch('builtins.print') as output:
                self.assertFalse(cli.arm(plan()))
                service.assert_not_called()
                self.assertEqual(load_state(path), old)
                self.assertTrue(any('较小配额' in str(c) for c in output.call_args_list))
                self.assertTrue(cli.arm(plan()))
            self.assertTrue(permits_fit(load_state(path)))
            self.assertFalse(permits_fit(old))
            self.assertEqual(load_state(path)['max_successful_starts'], 1)

    def test_consumed_approval_is_archived_and_new_files_are_private(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'grant.json'
            old = cli.build_grant(plan(), {'authorization_sequence': 2}, NOW)
            old.update(authorization_consumed=True, automatic_executor_enabled=False)
            save_state(path, old)
            new = cli.replace_grant(plan(), grant_path=path)
            archives = list((path.parent / 'authorization-history').glob('*.json'))
            self.assertEqual(new['authorization_sequence'], 4)
            self.assertEqual(len(archives), 1)
            self.assertEqual(load_state(archives[0]), old)
            for item in (path, archives[0]):
                self.assertEqual(item.stat().st_mode & 0o777, 0o600)

    def test_terminal_auth_failure_invokes_existing_updater_then_continues(self):
        state = cli.build_grant(plan(), now=NOW)
        state['phase'] = 'waiting_auth'
        final = {**state, 'phase': 'succeeded', 'authorization_consumed': True}
        with patch('start_monitor.sys.stdin.isatty', return_value=True), \
             patch('start_monitor.load_state', side_effect=[state, final]), \
             patch('start_monitor.run_token_update', return_value=0) as update, \
             patch('start_monitor.time.sleep'), patch('builtins.print'):
            cli.watch()
        update.assert_called_once_with()

    def test_preflight_auth_failure_nests_updater_without_reauthorizing_on_failure(self):
        with patch('start_monitor.sys.stdin.isatty', return_value=True), \
             patch('start_monitor.load_state', return_value=plan()), \
             patch('start_monitor.arm', side_effect=[AuthenticationError(), False]) as arm, \
             patch('start_monitor.run_token_update', return_value=0) as update, \
             patch('builtins.print'):
            self.assertEqual(cli.main(['arm']), 0)
        self.assertEqual(arm.call_count, 2)
        update.assert_called_once_with()

    def test_updated_env_interrupts_auth_backoff_without_service_restart(self):
        with patch('one_time_start.credential_version', side_effect=[(1, 10), (2, 10)]), \
             patch('one_time_start.time.sleep') as sleep:
            wait_for_next_check(900, 'fake.env', (1, 10), watch_credential=True)
        sleep.assert_called_once()
        self.assertLessEqual(sleep.call_args.args[0], 2)

    def test_configure_saves_only_plan_never_touches_running_authorization(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'plan.json'
            grant = Path(folder) / 'previous.json'
            previous = cli.build_grant(plan(), now=NOW)
            save_state(grant, previous)
            original = grant.read_bytes()
            answers = ['ITestInstance', 'MACHTestMachine', '4090-48G', 'bad time',
                       'now', '-1', '3.00']
            with patch.object(cli, 'PLAN', path), patch.object(cli, 'GRANT', grant), \
                 patch('builtins.input', side_effect=answers), patch('builtins.print'):
                cli.configure()
            self.assertEqual(grant.read_bytes(), original)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_arm_refuses_active_before_cloud_or_service_calls(self):
        previous = cli.build_grant(plan(), {'authorization_sequence': 2}, NOW)
        with patch('start_monitor.load_state', return_value=previous), \
             patch('start_monitor.CloudAPI') as api, \
             patch('start_monitor.systemctl') as service, patch('builtins.print'):
            with self.assertRaises(ValueError):
                cli.arm(plan())
        api.assert_not_called()
        service.assert_not_called()

    def test_identity_failure_names_fields_and_cannot_create_or_start_new_task(self):
        with patch('start_monitor.load_state', return_value={}), \
             patch('start_monitor.refresh_environment'), \
             patch('start_monitor.selected_config', return_value={}), \
             patch('start_monitor.CloudAPI'), \
             patch('start_monitor.identity', side_effect=SafetyError(
                 'instance_configuration_does_not_match_authorization: unit')), \
             patch('start_monitor.systemctl') as service, \
             patch('start_monitor.replace_grant') as replace, \
             patch('builtins.input') as confirmation, patch('builtins.print'):
            with self.assertRaisesRegex(ValueError, '不匹配字段：unit'):
                cli.arm(plan())
        service.assert_not_called()
        replace.assert_not_called()
        confirmation.assert_not_called()

    def test_service_guard_cannot_stop_other_project_service(self):
        with patch('start_monitor.subprocess.run') as run:
            run.return_value.stdout = '/usr/bin/python3 /another/project/worker.py'
            with self.assertRaises(ValueError):
                cli.systemctl('stop', cli.SERVICE)
            self.assertEqual(run.call_count, 1)

    def test_stop_works_with_and_without_legacy_timer(self):
        for load_state, units in [('not-found', [cli.SERVICE]), ('loaded', [cli.TIMER, cli.SERVICE])]:
            with self.subTest(load_state=load_state), patch('start_monitor.subprocess.run') as run, \
                 patch('start_monitor.os.geteuid', return_value=0):
                run.side_effect = [CompletedProcess([], 0, str(cli.ROOT / 'one_time_start.py')),
                                   CompletedProcess([], 0, load_state + '\n'), CompletedProcess([], 0)]
                cli.systemctl('stop', cli.TIMER, cli.SERVICE)
                run.assert_called_with(['systemctl', 'stop', *units], check=True)

    def test_non_terminal_watch_refuses_to_attempt_hidden_token_input(self):
        with patch('start_monitor.sys.stdin.isatty', return_value=False), \
             patch('start_monitor.run_token_update') as update:
            with self.assertRaises(ValueError):
                cli.watch()
        update.assert_not_called()


if __name__ == '__main__':
    unittest.main()

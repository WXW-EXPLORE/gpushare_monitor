"""Use dummy credentials and temporary files; never read the real .env."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from gpushare_monitor import AuthenticationError, ProbeError
from update_token import (
    KEY, InstanceAuthError, InstanceReadError, SaveError, TokenFormatError, UpdateConfigError,
    main, normalize_token, replace_authorization, update, write_env,
)


class TokenUpdateTests(unittest.TestCase):
    def test_accepts_browser_header_or_token_and_rejects_multiline_shell_values(self):
        for value in ('dummy-token', 'Bearer dummy-token', 'Authorization: Bearer dummy-token'):
            self.assertEqual(normalize_token(value), 'Bearer dummy-token')
        for value in ('', 'abc\nSMTP_PASSWORD=changed', '$(bad)', 'a"b', 'a b'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_token(value)

    def test_browser_variations_preserve_full_suffix_and_round_trip_through_env(self):
        raw = 'demo.part.part.MiXed-9_~+/=:a|z%20=='
        for v in (raw, f'Bearer {raw}', f'authorization :  bearer\t{raw}',
                  f'Authorization：Bearer {raw}', f'"Bearer {raw}"',
                  f"'Authorization: Bearer {raw}'", f'"Authorization": "Bearer {raw}",',
                  f'\ufeffAuthorization: "Bearer {raw}"'):
            with self.subTest(v=v):
                self.assertEqual(normalize_token(v), 'Bearer ' + raw)
                entry = replace_authorization('', v).split('=', 1)[1]
                self.assertEqual(shlex.split(entry, comments=True), ['Bearer ' + raw])

    def test_rejects_incomplete_or_untrusted_header_input(self):
        for v in ('Bearer', 'Authorization:', 'Bearer null', 'Bearer undefined',
                  'Authorization: Bearer a\r\nCookie: b', 'Bearer a\nb', 'Bearer demo…',
                  'Bearer a"b', 'b $(test)', 'x`command`', 'Bearer a\\b', 'Bearer a;run'):
            with self.subTest(v=v), self.assertRaises(TokenFormatError):
                normalize_token(v)

    def test_bound_instance_must_also_validate_before_saving(self):
        with tempfile.TemporaryDirectory() as folder:
            env_path = Path(folder) / '.env'
            existing = KEY + '="Bearer old-value"\nSMTP_PASSWORD=unchanged\n'
            env_path.write_text(existing)
            cfg = json.loads((Path(__file__).resolve().parent.parent /
                              'config.my-instance.example.json').read_text())
            cfg['target']['instance_id'] = 'IExample'
            config_path = Path(folder) / 'config.json'
            config_path.write_text(json.dumps(cfg))
            with patch.dict(os.environ, {KEY: 'Bearer old-value'}), \
                 patch('update_token.fetch_json'), patch('update_token.inventory_instance') as read:
                for error, expected in [(AuthenticationError(), InstanceAuthError),
                                        (ProbeError(), InstanceReadError)]:
                    read.side_effect = error
                    with self.assertRaises(expected):
                        update(env_path, config_path, 'Bearer demo.part.suffix')
                    self.assertEqual(env_path.read_text(), existing)
                    self.assertEqual(os.environ[KEY], 'Bearer old-value')
                def verify(item, now):
                    self.assertEqual(item['target']['instance_id'], 'IExample')
                    self.assertEqual(os.environ[KEY], 'Bearer demo.part.suffix')
                read.side_effect = verify
                update(env_path, config_path, 'authorization: Bearer demo.part.suffix')
                self.assertEqual(env_path.read_text(), existing.replace('old-value', 'demo.part.suffix'))
                self.assertEqual(os.environ[KEY], 'Bearer old-value')
                self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)

    def test_cli_diagnoses_stages_without_disclosing_input_or_exceptions(self):
        secret = 'private-test.part.suffix'
        denied = AuthenticationError(secret)
        denied.__cause__ = HTTPError('https://example.com', 401, secret, {}, None)
        network = ProbeError(secret)
        network.__cause__ = URLError(secret)
        cases = [(denied, 'HTTP 401'), (InstanceAuthError(secret), '实例接口拒绝'),
                 (InstanceReadError(secret), '无法核实绑定实例'), (network, '网络'),
                 (ProbeError(secret), '分页'), (SaveError(secret), '保存失败'),
                 (UpdateConfigError(secret), 'config.json'), (TokenFormatError(secret), '输入格式不符合')]
        for err, expected in cases:
            stream = io.StringIO()
            with self.subTest(expected=expected), patch('sys.stdin.isatty', return_value=True), \
                 patch('update_token.getpass.getpass', return_value=secret), \
                 patch('update_token.update', side_effect=err), patch('update_token.subprocess.run') as run, \
                 contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                self.assertEqual(main(), 1)
                self.assertIn(expected, stream.getvalue())
                self.assertNotIn(secret, stream.getvalue())
                run.assert_not_called()

    def test_replaces_duplicate_active_assignments_and_preserves_mail_configuration(self):
        text = ('# token comment\nSMTP_PASSWORD="dummy mail value"\n'
                f'{KEY}="Bearer old"\nexport {KEY}=another-old\nIMAP_PORT=993\n')
        result = replace_authorization(text, 'new-dummy-token')
        self.assertEqual(result.count(KEY + '='), 1)
        self.assertNotIn('another-old', result)
        self.assertIn('SMTP_PASSWORD="dummy mail value"\n', result)
        self.assertTrue(result.endswith('IMAP_PORT=993\n'))
        self.assertEqual(replace_authorization('IMAP_PORT=993', 'dummy'),
                         'IMAP_PORT=993\n' + KEY + '="Bearer dummy"\n')

    def test_atomic_update_is_private_and_cleans_temporary_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.env'
            path.write_text(f'{KEY}="Bearer old"\nSMTP_HOST=unchanged\n')
            path.chmod(0o644)
            write_env(path, 'dummy')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertIn('SMTP_HOST=unchanged', path.read_text())
            self.assertEqual(list(Path(folder).glob('.env-update-*')), [])

    def test_invalid_token_leaves_file_and_process_environment_untouched(self):
        with tempfile.TemporaryDirectory() as folder:
            env_path = Path(folder) / '.env'
            original = f'{KEY}="Bearer old"\nSMTP_HOST=unchanged\n'
            env_path.write_text(original)
            config_path = Path(folder) / 'config.json'
            cfg = json.loads((Path(__file__).resolve().parent.parent /
                              'config.my-instance.example.json').read_text())
            cfg['source']['headers'] = {'Authorization': 'env:' + KEY}
            config_path.write_text(json.dumps(cfg))
            with patch.dict(os.environ, {KEY: 'Bearer existing'}):
                with patch('update_token.fetch_json', side_effect=AuthenticationError()):
                    with self.assertRaises(AuthenticationError):
                        update(env_path, config_path, 'new-dummy')
                self.assertEqual(env_path.read_text(), original)
                self.assertEqual(os.environ[KEY], 'Bearer existing')
                def checked_fetch(_source):
                    self.assertEqual(os.environ[KEY], 'Bearer new-dummy')
                    return {'status': 0, 'data': {'list': [], 'total': 0}}
                with patch('update_token.fetch_json', side_effect=checked_fetch):
                    update(env_path, config_path, 'new-dummy')
                self.assertIn('Bearer new-dummy', env_path.read_text())
                self.assertEqual(os.environ[KEY], 'Bearer existing')


if __name__ == '__main__':
    unittest.main()

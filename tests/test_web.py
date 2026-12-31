import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import web_actions as ops
import start_monitor as sm
try:
    import web_console as web
except ModuleNotFoundError as exc:
    if exc.name != 'flask':
        raise
    web = None


@unittest.skipIf(web is None, 'Install requirements-web.txt for HTTP tests')
class Login(unittest.TestCase):
    def setUp(self):
        self.client = web.app.test_client()
        self.base = 'https://' + web.HOST
        self.headers = {'Origin': self.base, 'X-GSM': '1'}
        self.mail = 'private@example.test'
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.private = Path(temp.name) / '.env.web'
        self.set_binding(self.mail)
        self.patchers = [patch.object(web,'PRIVATE',self.private),
                         patch.dict(os.environ, SMTP_TO=self.mail, CONTROL_AUTHORIZED_FROM=self.mail),
                         patch.object(sm, 'refresh_environment'), patch.object(web, 'send_mail'),
                         patch.object(web, 'local_action')]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)
        for table in [web.sessions, web.challenges, web.events]:
            table.clear()

    def set_binding(self, address):
        self.private.write_text(f'WEB_HOST={web.HOST}\nWEB_LOGIN_EMAIL={address}\n')
        self.private.chmod(0o600)

    def test_other_mailbox_never_gets_a_valid_challenge(self):
        response = self.post('code', email='unrelated@example.test')
        self.assertNotIn(response.json['challenge'], web.challenges)
        web.send_mail.assert_not_called()
        good = self.issue()
        self.assertEqual(self.post('login', challenge=response.json['challenge'],
                                   code=good['code']).status_code, 400)
        self.assertFalse(web.sessions)

    def test_mail_settings_alone_cannot_transfer_access(self):
        other = 'other@example.test'
        with patch.dict(os.environ, SMTP_TO=other, CONTROL_AUTHORIZED_FROM=other):
            self.assertEqual(self.post('code', email=other).status_code, 503)
        web.send_mail.assert_not_called()

    def test_invalid_private_file_fails_closed(self):
        self.private.chmod(0o644)
        self.assertEqual(self.post('code', email=self.mail).status_code, 503)
        self.set_binding(self.mail + ',other@example.test')
        self.assertEqual(self.post('code', email=self.mail).status_code, 503)
        self.set_binding(self.mail)
        with self.private.open('a') as f:
            f.write('WEB_LOGIN_EMAIL=other@example.test\n')
        self.assertEqual(self.post('code', email=self.mail).status_code, 503)
        self.private.unlink()
        self.assertEqual(self.post('code', email=self.mail).status_code, 503)
        web.send_mail.assert_not_called()

    def test_challenge_cannot_survive_change_of_identity(self):
        data = self.issue()
        other = 'other@example.test'
        self.set_binding(other)
        with patch.dict(os.environ, SMTP_TO=other, CONTROL_AUTHORIZED_FROM=other):
            self.assertEqual(self.post('login', **data).status_code, 400)
        self.assertFalse(web.sessions)

    def test_session_rechecked_before_writes(self):
        session = self.post('login', **self.issue())
        self.headers['X-Session'] = session.json['csrf']
        self.private.unlink()
        self.assertEqual(self.post('arm',confirm='START').status_code,503)
        self.assertFalse(web.sessions)
        web.local_action.assert_not_called()

    def post(self, op, **data):
        return self.client.post(web.BASE+'api/'+op, base_url=self.base, headers=self.headers, json=data)

    def issue(self):
        r = self.post('code', email=self.mail)
        self.assertEqual(r.status_code, 200)
        code = re.search(r'\d{6}', web.send_mail.call_args.args[1])[0]
        self.assertNotIn(code.encode(), r.data)
        return dict(challenge=r.json['challenge'], code=code)

    def test_guards(self):
        for action in ['token','arm','cancel','control','status','instance','history']:
            self.assertEqual(self.post(action).status_code, 401)
        web.local_action.assert_not_called()
        self.assertEqual(self.post('code',email='unknown@example.test').status_code, 200)
        web.send_mail.assert_not_called()
        self.assertEqual(self.post('token',token='a'*20000).status_code,413)
        self.headers['Origin']='https://example.test'
        self.assertEqual(self.post('code', email=self.mail).status_code,403)
        web.send_mail.assert_not_called()

    def test_session(self):
        data = self.issue()
        self.assertEqual(self.post('code',email=self.mail).status_code,429)
        response = self.post('login', **data)
        self.assertEqual(response.status_code,200)
        for attr in ['Secure','HttpOnly','SameSite=Strict','Path='+web.BASE]:
            self.assertIn(attr,response.headers['Set-Cookie'])
        self.assertEqual(self.post('login', **data).status_code,400)
        self.assertEqual(self.post('status').status_code,401)
        self.headers['X-Session']=response.json['csrf']
        with patch.object(web,'snapshot',return_value=dict(active=True)):
            self.assertTrue(self.post('status').json['active'])
        web.local_action.return_value={'ok':True}
        self.assertEqual(self.post('token',token='fake',action='arm').status_code,200)
        web.local_action.assert_called_once_with(dict(action='token',token='fake'))
        self.assertEqual(self.post('logout').status_code,200)
        self.assertEqual(self.post('status').status_code,401)

    def test_failed_attempts(self):
        data = self.issue()
        for _ in range(5):
            self.assertEqual(self.post('login',challenge=data['challenge'],code='bad').status_code,400)
        self.assertEqual(self.post('login',**data).status_code,400)

    def test_expiry(self):
        data = self.issue()
        web.challenges[data['challenge']]['expires']=0
        self.assertEqual(self.post('login',**data).status_code,400)


class Actions(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.machine=dict(instance_id='Ifake001',machine_id='MACHfake123',gpu_model='Test',gpu_count=1)
        for item in [patch.object(sm,'ROOT',root),patch.object(sm,'GRANT',root/'grant'),
                     patch.object(ops,'CONFIG',root/'config'),patch.object(ops,'ENV',root/'.env'),
                     patch.object(ops,'control'),patch.object(ops,'unit_state',return_value='inactive'),
                     patch.object(sm,'selected_config'),patch.object(sm,'identity'),
                     patch.object(sm,'refresh_environment'),patch.object(sm,'CloudAPI'),
                     patch.object(ops.subprocess,'run')]:
            item.start()
            self.addCleanup(item.stop)
        ops.subprocess.run.return_value.returncode=0
        ops.save_state(ops.CONFIG,dict(target=self.machine))
        self.data=dict(action='arm',price='3',when='now',confirm='START', version=ops.version({}, self.machine))

    def test_lifecycle(self):
        ops.execute(self.data)
        ops.control.assert_called_once_with('start',sm.SERVICE)
        state=ops.load_state(sm.GRANT)
        self.assertTrue(ops.active(state))
        self.assertEqual(state['max_successful_starts'],1)
        self.assertTrue(state['prohibit_retention_changes'])
        self.assertRaises(ops.Refused, ops.execute, self.data)
        cancel=dict(action='cancel',version=self.data['version'],confirm='CANCEL')
        self.assertRaises(ops.Refused, ops.execute,cancel)
        cancel['version']=ops.version(state,self.machine)
        ops.save_state(sm.GRANT,dict(state,pending_request=True))
        self.assertRaises(ops.Refused,ops.execute,cancel)
        self.assertEqual(ops.control.call_count,1)
        ops.save_state(sm.GRANT,state)
        ops.unit_state.return_value='active'
        ops.execute(cancel)
        ops.control.assert_called_with('stop',sm.SERVICE)
        self.assertFalse(ops.active(ops.load_state(sm.GRANT)))
        self.assertRaises(ops.Refused,ops.execute,cancel)
        sm.CloudAPI.return_value.start.assert_not_called()

    def test_invalid(self):
        for overrides in [dict(price='0'),dict(price='NaN'),dict(confirm=''),dict(when='Yesterday'),
                          dict(instance_id='Iother'),dict(tmpQuota='10'),dict(action='stop')]:
            self.assertRaises(ops.Refused,ops.execute,dict(self.data,**overrides))
        self.assertFalse(sm.GRANT.exists())
        ops.control.assert_not_called()

    def test_start_failure(self):
        ops.control.side_effect=OSError()
        self.assertRaises(ops.Refused,ops.execute,self.data)
        self.assertFalse(ops.active(ops.load_state(sm.GRANT)))

    def test_token(self):
        with patch.object(ops.tokens,'update') as update:
            update.side_effect=ops.AuthenticationError('private')
            with self.assertRaises(ops.Refused) as caught:
                ops.execute(dict(action='token',token='private'))
            self.assertNotIn('private',str(caught.exception))
            ops.control.assert_not_called()
            update.side_effect=None
            ops.unit_state.return_value='active'
            ops.execute(dict(action='token',token='test'))
            ops.control.assert_called_once_with('restart',ops.MONITOR)

    def test_beijing_schedule_and_current_target(self):
        ops.execute(dict(self.data, when='2099-12-20 08:30', price='2.95'))
        grant=ops.load_state(sm.GRANT)
        self.assertEqual(grant['not_before'],'2099-12-20T00:30:00+00:00')
        self.assertEqual(grant['max_total_hourly_price_cny'],'2.95')
        self.assertTrue(all(grant[k]==v for k,v in self.machine.items()))

    def test_race_on_cancel_keeps_pending_request(self):
        ops.execute(self.data)
        old=ops.load_state(sm.GRANT)
        data=dict(action='cancel',version=ops.version(old,self.machine),confirm='CANCEL')
        ops.unit_state.return_value='active'
        def racing_stop(verb, unit):
            if verb=='stop':
                ops.save_state(sm.GRANT,dict(old,pending_request=True,phase='dispatching'))
        ops.control.side_effect=racing_stop
        self.assertRaises(ops.Refused,ops.execute,data)
        self.assertTrue(ops.load_state(sm.GRANT)['pending_request'])
        ops.control.assert_called_with('start',sm.SERVICE)


@unittest.skipIf(web is None, 'Install requirements-web.txt for HTTP tests')
class StartHistory(unittest.TestCase):
    def test_history_limits_fields_and_omits_live_or_pending_grant(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sm, 'GRANT', Path(tmp)/'active.json'):
            folder = Path(tmp)/'authorization-history'
            sample = dict(authorization_id='first', instance_id='Idemo', machine_id='Mdemo',
                          gpu_model='DEMO-24G', recorded_at='2026-01-01T00:00:00+08:00',
                          phase='succeeded', private_note='omitted')
            ops.save_state(folder / 'first.json', sample)
            ops.save_state(folder / 'second.json', dict(sample, authorization_id='second',
                phase='external_start', armed_at='2026-01-02T00:00:00+08:00'))
            (folder / 'broken.json').write_text('{')
            ops.save_state(sm.GRANT, sample)
            data = web.start_history()
            self.assertEqual(data['skipped'], 1)
            self.assertEqual([r['outcome'] for r in data['entries']], ['external', 'success'])
            self.assertNotIn('omitted', str(data))
            for extra in [dict(automatic_executor_enabled=True), dict(pending_request=True)]:
                ops.save_state(sm.GRANT, dict(sample, **extra))
                self.assertEqual(len(web.start_history()['entries']), 1)

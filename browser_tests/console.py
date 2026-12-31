"""Real browser + Flask over loopback HTTPS. No production credentials, GPU requests or systemd."""
import json
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
from contextlib import contextmanager, ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from werkzeug.serving import make_server

import web_console as web
from gpushare_monitor import target_signature
import web_actions as ops
import start_monitor as sm

EMAIL = 'reader@example.test'
INSTANCE = 'IdemoInstance1234567890'
MACHINE = 'MACHdemoLongIdentifier0123456789ABCD'
SCREENS = Path('screenshots')


@contextmanager
def dashboard():
    """Use a new working directory and new auth/session state for every scenario."""
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        root = Path(temp)
        shutil.copytree(sm.ROOT / 'web', root / 'web')
        config = json.loads((sm.ROOT / 'config.my-instance.example.json').read_text())
        config['target'].update(instance_id=INSTANCE, machine_id=MACHINE)
        ops.save_state(root / 'config.json', config)
        env = root / '.env'
        env.write_text(f'SMTP_TO={EMAIL}\nCONTROL_AUTHORIZED_FROM={EMAIL}\n'
                       'IMAP_USER=monitor@example.test\nIMAP_HOST=example.test\n'
                       f'IMAP_PASSWORD=dummy\nCONTROL_SECRET={secrets.token_hex(32)}\n')
        env.chmod(0o600)
        state = root / 'state' / 'state.json'
        ops.save_state(state, dict(signature=target_signature(config),last_status='available', free_gpus=1, errors=0,
                                   last_check=sm.utcnow().isoformat()))
        fixture = SimpleNamespace(code=None, calls=[], state=state, env=env)
        units = {ops.MONITOR: 'active', sm.SERVICE: 'inactive', sm.TIMER: 'inactive'}

        def deliver(subject, body):
            fixture.code = re.search(r'\b[0-9]{6}\b', body)[0]
            assert fixture.code not in subject

        def control(verb, unit):
            fixture.calls.append((verb, unit))
            units[unit] = 'inactive' if verb == 'stop' else 'active'

        def action(payload):
            try:
                return dict(ok=True, message=ops.execute(payload))
            except ops.Refused as exc:
                return dict(ok=False, message=str(exc))

        class TestAPI:
            def __init__(self, cfg):
                assert cfg['source']['kind'] == 'gpushare_market'

            def instance(self, instance_id):
                if instance_id == 'Imissing':
                    raise sm.SafetyError('exact_instance_missing_or_duplicated')
                return dict(instanceId=instance_id, machineId=MACHINE, unit=1,
                            machine=dict(gpuName='4090-48G', vmType='docker'), skuName='payg',
                            status='stop', isPending=0, payType='postpaid', deleted=0)

        def stub(obj, key, value):
            stack.enter_context(patch.object(obj, key, value))

        # Fail closed even if an unexpected path tries to reach an external API.
        original_connect = socket.socket.connect

        def loopback(sock, addr):
            if not isinstance(addr, tuple) or addr[0] not in ('127.0.0.1', '::1'):
                raise AssertionError('Unexpected external connection')
            return original_connect(sock, addr)

        stub(socket.socket, 'connect', loopback)
        stub(sm, 'ROOT', root)
        stub(sm, 'GRANT', state.parent / 'grant.json')
        stub(ops, 'CONFIG', root / 'config.json')
        stub(ops, 'ENV', env)
        stub(ops, 'STATE', state)
        stub(ops, 'unit_state', units.__getitem__)
        stub(ops, 'control', control)
        stub(ops, 'subprocess', SimpleNamespace(run=lambda *a, **kw: SimpleNamespace(returncode=0)))
        stub(sm, 'CloudAPI', TestAPI)
        stub(ops.registry.worker, 'CloudAPI', TestAPI)
        stub(ops.tokens, 'fetch_json', lambda *args: {})
        stub(ops.tokens, 'inventory_instance', lambda *args: None)
        stub(web, 'send_mail', deliver)
        stub(web, 'local_action', action)
        for table in (web.challenges, web.sessions, web.events):
            table.clear()
        with make_server('127.0.0.1', 0, web.app, ssl_context='adhoc') as server:
            stub(web, 'HOST', f'127.0.0.1:{server.server_port}')
            stack.enter_context(patch.dict(web.app.config, TRUSTED_HOSTS=['127.0.0.1']))
            private = root / '.env.web'
            private.write_text(f'WEB_HOST={web.HOST}\nWEB_LOGIN_EMAIL={EMAIL}\n')
            private.chmod(0o600)
            stub(web, 'PRIVATE', private)
            fixture.url = 'https://' + web.HOST + web.BASE
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield fixture
            finally:
                server.shutdown()
                thread.join()


def exercise(browser, width):
    from playwright.sync_api import expect
    ctx = browser.new_context(ignore_https_errors=True, viewport=dict(width=width, height=840),
                              timezone_id='America/New_York', locale='zh-CN', has_touch=width < 600)
    page = ctx.new_page()
    page.set_default_timeout(8000)
    errors = []
    page.on('pageerror', lambda exc: errors.append(str(exc)))
    el = page.locator

    def capture(name):
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth'), name
        page.screenshot(path=SCREENS / f'{width}-{name}.png', full_page=True)

    def submit(word):
        el('#word').fill(word)
        el('#accept').click()

    try:
        with dashboard() as fixture:
            page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(fixture.url)
                       else r.abort())
            assert page.goto(fixture.url).status == 200
            expect(el('#login')).to_be_visible()
            expect(el('#dashboard')).to_be_hidden()
            assert INSTANCE not in page.content() and MACHINE not in page.content()
            capture('login')
            el('#email').fill(EMAIL)
            el('#send').click()
            expect(el('#loginNote')).to_contain_text('如邮箱已绑定')
            assert fixture.code and fixture.code not in page.content()
            el('#code').fill(f'{(int(fixture.code)+1)%1000000:06}')
            el('#signin .wide').click()
            expect(el('#loginNote')).to_contain_text('无效')
            el('#code').fill(fixture.code)
            el('#signin .wide').click()
            expect(el('#dashboard')).to_be_visible()
            cookie, = ctx.cookies()
            assert cookie['httpOnly'] and cookie['secure'] and cookie['sameSite'] == 'Strict'
            assert cookie['path'] == web.BASE
            page.reload()
            expect(el('#stock')).to_contain_text('1 张空闲')
            expect(el('#machine')).to_have_text(MACHINE)
            expect(el('#instance')).to_have_text(INSTANCE)
            expect(el('#freeTotal')).to_have_text('1 张')
            for name in ['launch', 'tokenDialog', 'history', 'liveSummary']:
                expect(el('#'+name)).to_be_hidden()
            capture('overview')
            stock = ops.load_state(fixture.state)
            ops.save_state(fixture.state, dict(stock, last_status='not_listed'))
            el('#refresh').click()
            expect(el('#freeTotal')).to_have_text('未列出')
            ops.save_state(fixture.state, stock)
            el('#refresh').click()
            expect(el('#freeTotal')).to_have_text('1 张')
            el('#historyBtn').click()
            expect(el('#historyRows')).to_contain_text('还没有')
            el('#closeHistory').click()
            el('#startBtn').click()
            for name in ['choice', 'timing', 'cost']:
                expect(el('#'+name)).to_have_value('')
            expect(el('#review')).to_be_disabled()
            el('#choice').select_option(INSTANCE)
            expect(el('#choiceText')).to_contain_text(INSTANCE)
            for size in ([820, width] if width > 600 else [320, width]):
                page.set_viewport_size(dict(width=size, height=840))
                expect(el('#timing + .chevron')).to_be_visible()
                for selector in ['#machine', '#instance', '#choiceText', '.stock', '.task']:
                    bounds = el(selector).evaluate("""node => {
                        const right = node.getBoundingClientRect().right;
                        const outside = [...node.querySelectorAll('*')].filter(n =>
                            n.getBoundingClientRect().right > right + 0.1);
                        return [node.scrollWidth, node.clientWidth,
                                outside.map(n => n.id || n.className || n.tagName)];
                    }""")
                    if bounds[0] > bounds[1]:
                        page.screenshot(path=SCREENS / f'{size}-overflow.png', full_page=True)
                        print(el(selector).evaluate('''node => [...node.querySelectorAll('*')]
                            .filter(e => e.scrollWidth > e.clientWidth && e.clientWidth > 0)
                            .map(e => [e.id || e.className || e.tagName,e.scrollWidth,e.clientWidth])'''))
                    assert bounds[0] <= bounds[1], (size, selector, bounds)
                arrow = el('#timing + .chevron').bounding_box()
                field = el('#timing').bounding_box()
                gap = field['x'] + field['width'] - arrow['x'] - arrow['width']
                assert 14 <= gap <= 20, gap
                assert el('#timing + .chevron').evaluate('n => getComputedStyle(n).pointerEvents') == 'none'
            el('#timing').select_option('later')
            el('#cost').fill('3.15')
            capture('plan')
            el('#closeLaunch').click()
            el('#query').click()
            expect(el('#cloud')).to_contain_text('已关机')
            el('#tokenBtn').click()
            el('#token').fill('temporary')
            el('#closeToken').click()
            el('#tokenBtn').click()
            expect(el('#token')).to_have_value('')
            el('#token').fill('not a token')
            el('#update button').click()
            expect(el('#tokenNote')).to_contain_text('格式无效')
            assert not fixture.calls
            el('#token').fill('Bearer dummy.browser.test')
            el('#update button').click()
            expect(el('#toast')).to_contain_text('Token 已保存')
            expect(el('#token')).to_have_value('')
            assert 'dummy.browser.test' in fixture.env.read_text()
            assert fixture.env.stat().st_mode & 0o777 == 0o600
            assert fixture.calls == [('restart', ops.MONITOR)]
            el('#add').click()
            el('#instanceInput').fill('Imissing')
            expect(el('#feedback')).to_contain_text('未保存')
            expect(el('#savedCount')).to_have_text('0')
            el('#saveEdit').click()
            expect(el('#savedList .invalid')).to_contain_text('未查到')
            expect(el('#queueCount')).to_have_text('1')
            el('#startBtn').click()
            expect(el('#cost')).to_have_value('')
            el('#addStart').click()
            el('#alias').fill('共享机器')
            el('#instanceInput').fill('Isecond')
            el('#saveEdit').click()
            expect(el('#editor')).to_be_hidden()
            expect(el('#choice')).to_have_value('')
            expect(el('#queueCount')).to_have_text('2')
            expect(el('#queueList .gpu').last).to_contain_text('48 GB')
            el('#closeLaunch').click()
            capture('queue')
            el('#queueList .move').last.click()
            el('#saveEdit').click()
            expect(el('#queueCount')).to_have_text('1')
            page.reload()
            expect(el('#savedCount')).to_have_text('2')
            el('#savedTab').click()
            el('#savedList .invalid .remove').click()
            el('#saveEdit').click()
            expect(el('#savedCount')).to_have_text('1')
            el('#startBtn').click()
            el('#choice').select_option('Isecond')
            expect(el('#promotion')).to_contain_text('自动加入')
            el('#timing').select_option('later')
            el('#date').fill('2099-12-20T08:30')
            el('#cost').fill('2.95')
            el('#review').click()
            expect(el('#details')).to_contain_text('2099-12-20 08:30')
            for identifier in [MACHINE, 'Isecond']:
                expect(el('#details')).to_contain_text(identifier)
            assert el('#dialog').evaluate('n => n.scrollWidth <= n.clientWidth')
            capture('confirm')
            submit('NO')
            expect(el('#dialogNote')).to_contain_text('START')
            assert not sm.GRANT.exists()
            submit('START')
            expect(el('#liveSummary')).to_be_visible()
            grant = ops.load_state(sm.GRANT)
            assert grant['instance_id']=='Isecond'
            expect(el('#queueCount')).to_have_text('2')
            expect(el('#queueList .hold')).to_have_count(1)
            assert grant['not_before'] == '2099-12-20T00:30:00+00:00'
            assert grant['max_total_hourly_price_cny'] == '2.95'
            assert grant['max_successful_starts'] == 1
            assert fixture.calls[-1] == ('start', sm.SERVICE)
            expect(el('#plan')).to_be_hidden()
            el('#liveSummary').click()
            expect(el('#cancel')).to_be_visible()
            capture('task')
            el('#cancel').click()
            submit('CANCEL')
            expect(el('#liveSummary')).to_be_hidden()
            expect(el('#launch')).to_be_hidden()
            assert not ops.active(ops.load_state(sm.GRANT))
            assert fixture.calls[-1] == ('stop', sm.SERVICE)
            expect(el('#queueCount')).to_have_text('2')
            for i in range(7):
                demo = dict(grant, phase='succeeded', authorization_consumed=True,
                            authorization_id=f'demo{i}', instance_id=INSTANCE,
                            armed_at=f'2024-01-0{i+1}T08:00:00+08:00',
                            not_before=f'2024-01-0{i+1}T09:00:00+08:00', start_attempts_used=1,
                            confirmed_running_at=f'2024-01-0{i+1}T09:01:02+08:00')
                ops.save_state(sm.GRANT.parent / 'authorization-history' / f'demo{i}.json', demo)
            el('#historyBtn').click()
            expect(el('#historyRows .result').first).to_have_text('已取消')
            el('#nextHistory').click()
            expect(el('#historyRows details')).to_have_count(2)
            el('#historyFilter button').nth(1).click()
            expect(el('#historyRows .result').first).to_have_text('自动开机成功')
            el('#historyRows summary').first.click()
            expect(el('#historyRows dl').first).to_contain_text(MACHINE)
            assert el('#history').evaluate('n => n.scrollWidth <= n.clientWidth')
            capture('history')
            el('#closeHistory').click()
            el('#startBtn').click()
            for name in ['choice', 'timing', 'cost', 'date']:
                expect(el('#'+name)).to_have_value('')
            el('#choice').select_option(INSTANCE)
            el('#timing').select_option('now')
            el('#cost').fill('3')
            el('#review').click()
            expect(el('#details')).to_contain_text('立即开始')
            submit('START')
            expect(el('#liveSummary')).to_be_visible()
            grant = ops.load_state(sm.GRANT)
            assert grant['authorization_sequence'] == 2
            ops.save_state(sm.GRANT, dict(grant, pending_request=True, phase='verifying'))
            el('#refresh').click()
            expect(el('#warning')).to_contain_text('禁止重复开机或取消')
            el('#liveSummary').click()
            expect(el('#cancel')).to_be_hidden()
            expect(el('#plan')).to_be_hidden()
            el('#closeLaunch').click()
            el('#logout').click()
            expect(el('#login')).to_be_visible()
            assert not web.sessions
            assert not errors, errors
            print(f'PASS {width}px · full IDs, arrow inset, login, session, token, instance, schedule, cancel, immediate, pending, logout')
    finally:
        ctx.close()


if __name__ == '__main__':
    from playwright.sync_api import sync_playwright
    SCREENS.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        browser = getattr(pw, sys.argv[1]).launch()
        try:
            for viewport in (1366, 375):
                exercise(browser, viewport)
        finally:
            browser.close()

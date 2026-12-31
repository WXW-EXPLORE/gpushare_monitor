"""Single synchronous worker. OTPs and sessions live only in this process."""
import hmac
import json
import os
import re
import secrets
import socket
import stat
import time
from collections import deque

from flask import Flask, abort, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

import email_control
import start_monitor as sm
import web_actions as ops
import instance_queue as registry
from gpushare_monitor import target_configs, target_signature, legacy_signature
from gpushare_monitor import AuthenticationError, ProbeError, load_state, send_mail

PRIVATE = sm.ROOT / '.env.web'


def private_config():
    """Never derive the authorized identity from an HTTP request or mail settings."""
    try:
        with os.fdopen(os.open(PRIVATE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600
                    or metadata.st_uid != os.geteuid()):
                return {}
            settings = {}
            for line in stream:
                key, sep, value = line.strip().partition('=')
                if not sep or key in settings or key not in {'WEB_HOST', 'WEB_LOGIN_EMAIL'}:
                    return {}
                settings[key] = value
            return settings
    except (OSError, UnicodeError):
        return {}


BASE = '/gpushare-monitor/'
HOST = private_config().get('WEB_HOST', 'monitor.example.test')
COOKIE = '__Secure-gsm'
LIFETIME = 8 * 3600
app = Flask(__name__, static_folder=None)
app.config.update(MAX_CONTENT_LENGTH=ops.LIMIT, TRUSTED_HOSTS=[HOST])
challenges = {}
sessions = {}
events = {}
STATUS = {'available': '有可租 GPU', 'unavailable': '暂无可租 GPU', 'not_listed': '本轮未列出目标机器',
          'auth_failed': 'Token 失效', 'unknown': '读取失败，等待重试', 'notification_failed': '邮件发送失败'}


def limit(key, count, seconds):
    now = time.monotonic()
    queue = events.setdefault(key, deque())
    while queue and queue[0] <= now - seconds:
        queue.popleft()
    if len(queue) >= count:
        abort(429)
    queue.append(now)


def clean():
    for table in (sessions, challenges):
        for key, value in list(table.items()):
            if value['expires'] <= time.monotonic():
                del table[key]


def equal(a, b):
    return hmac.compare_digest(a.encode(), b.encode())


def login_address():
    settings = private_config()
    address = settings.get('WEB_LOGIN_EMAIL', '').lower()
    sm.refresh_environment(ops.ENV)
    if (not re.fullmatch(r'[a-z0-9._+%-]+@[a-z0-9.-]+', address)
            or settings.get('WEB_HOST') != HOST
            or not all(equal(address, os.environ.get(key, '').lower())
                       for key in ('SMTP_TO', 'CONTROL_AUTHORIZED_FROM'))):
        challenges.clear()
        sessions.clear()
        abort(503)
    return address


@app.before_request
def guard():
    if request.host != HOST or request.query_string:
        abort(400)
    if request.method == 'POST':
        if (request.headers.get('Origin') != 'https://' + HOST or
                request.mimetype != 'application/json' or request.headers.get('X-GSM') != '1'):
            abort(403)
        data = request.get_json()
        if type(data) is not dict or any(type(v) is not str for v in data.values()):
            abort(400)
        clean()


@app.after_request
def protect(response):
    response.headers.update({
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
        'X-Content-Type-Options': 'nosniff', 'X-Robots-Tag': 'noindex, nofollow',
        'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; "
                                   "img-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
                                   "base-uri 'none'; form-action 'self'",
    })
    return response


@app.errorhandler(Exception)
def error(exc):
    code = exc.code if isinstance(exc, HTTPException) else 500
    if code >= 500:
        app.logger.warning('web operation failed: %s', type(exc).__name__)
    return jsonify(message={401: '登录已过期，请重新验证邮箱。', 403: '请求来源或会话无效。',
                            413: '输入过长。', 429: '操作过于频繁，请稍后再试。',
                            503: '暂时无法完成操作，请刷新确认状态。'}.get(code, '请求未完成，请检查输入或稍后再试。')), code


@app.get(BASE)
@app.get(BASE + '<asset>')
def page(asset='index.html'):
    if asset not in ('index.html', 'app.js', 'style.css', 'mark.svg'):
        abort(404)
    return send_from_directory(sm.ROOT / 'web', asset)


@app.post(BASE + 'api/code')
def send_code():
    limit('requests', 30, 60)
    recipient = login_address()
    challenge = secrets.token_urlsafe(32)
    if equal(request.json.get('email', '').strip().lower(), recipient):
        limit('send', 1, 60)
        limit('hourly', 8, 3600)
        code = f'{secrets.randbelow(1000000):06d}'
        send_mail('【GPUShare】控制台登录验证',
                  f'你的登录验证码为 {code}，5 分钟内有效，仅可使用一次。\n'
                  f'请仅在 https://{HOST}{BASE} 输入。切勿转发。\n'
                  '如非本人操作，请忽略。此邮件不会启动实例或变更任务。')
        challenges[challenge] = dict(address=recipient, code=code, attempts=0,
                                     expires=time.monotonic() + 300)
    return jsonify(challenge=challenge)


@app.post(BASE + 'api/login')
def login():
    limit('verify', 40, 60)
    key = request.json.get('challenge', '')
    pending = challenges.get(key)
    if pending:
        pending['attempts'] += 1
        if pending['attempts'] >= 5:
            del challenges[key]
    if (not pending or not equal(pending['address'], login_address())
            or not equal(request.json.get('code', ''), pending['code'])):
        return jsonify(message='验证码无效或已过期，请在发送验证码的页面登录。'), 400
    challenges.clear()
    sessions.pop(request.cookies.get(COOKIE), None)
    sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    sessions[sid] = dict(address=pending['address'], csrf=csrf, expires=time.monotonic() + LIFETIME)
    response = jsonify(csrf=csrf)
    response.set_cookie(COOKIE, sid, secure=True, httponly=True, samesite='Strict', path=BASE,
                        max_age=LIFETIME)
    return response


def start_history():
    """Return only finished local authorizations. Never fetch or alter platform data."""
    folder = sm.GRANT.parent / 'authorization-history'
    entries = {}
    skipped = 0
    for path in [*sorted(folder.glob('*.json')), sm.GRANT]:
        try:
            if path.is_symlink():
                continue
            record = load_state(path)
            if not record:
                continue
            key = record.get('authorization_id') or path.name
            phase = record.get('phase')
            if path == sm.GRANT and (ops.active(record) or ops.uncertain(record)):
                entries.pop(key, None)
                continue
            recorded = record.get('armed_at') or record['recorded_at']
            order = sm.timestamp(recorded).timestamp()
            outcome = {'succeeded': 'success', 'external_start': 'external',
                       'cancelled': 'cancelled'}.get(phase, 'ended')
            entries[key] = (order, dict(
                instance=record['instance_id'], machine=record['machine_id'],
                label=registry.gpu_label(record), outcome=outcome, recorded=recorded,
                when=record.get('not_before'), price=record.get('max_total_hourly_price_cny'),
                confirmed=record.get('confirmed_running_at') if outcome in ('success','external') else None,
                attempts=record.get('start_attempts_used', 0)))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sm.SafetyError):
            skipped += 1
    return dict(entries=[entry for _, entry in sorted(entries.values(), key=lambda item: item[0],
                                                        reverse=True)], skipped=skipped)


def snapshot():
    cfg = load_state(ops.CONFIG)
    state, grant = load_state(ops.STATE), load_state(sm.GRANT)
    running = ops.active(grant)
    blocked = ops.uncertain(grant)
    worker = ops.unit_state(sm.SERVICE)
    phase = grant.get('phase')
    configs = {c['target']['instance_id']: c for c in target_configs(cfg)}
    records = []
    matched = False
    for row in registry.rows(cfg):
        instance = row['instance_id']
        item = configs.get(instance)
        history = {}
        if item:
            table = state.get('target_states', {})
            history = table.get(target_signature(item), table.get(legacy_signature(item), {}))
            if not history and state.get('signature') in (target_signature(item), legacy_signature(item)):
                history = state
        issue = row.get('issue')
        if history.get('binding_error') and history.get('last_check', '') >= row.get('checked_at',''):
            issue = '账户未查到实例或机器绑定已变化，请重新核验。'
        valid = not issue and bool(row.get('gpu_model'))
        machine = registry.binding(row) if valid else None
        locked = (running or blocked) and instance == grant.get('instance_id')
        if instance == grant.get('instance_id') and row.get('gpu_model'):
            matched = all(grant.get(k) == row.get(k) for k in registry.KEYS)
        status = history.get('last_status')
        records.append(dict(instance=instance, machine=row['machine_id'], model=row.get('gpu_model'),
                            count=row.get('gpu_count'), label=registry.gpu_label(row), alias=row.get('alias',''),
                            queued=row['queued'], locked=locked, issue=issue, valid=valid,
                            stock=STATUS.get(status, '等待库存查询'), notListed=status == 'not_listed',
                            errors=history.get('errors',0),
                            checked=history.get('last_check'), verified=row.get('checked_at'),
                            version=ops.version(grant, machine) if machine else '',
                            free=history.get('free_gpus') if status in ('available','unavailable') else None))
    live = running or blocked
    task = registry.find(cfg, grant.get('instance_id')) if live else None
    return dict(records=records, revision=registry.revision(cfg),
                taskId=grant.get('instance_id') if task and matched else None,
                version=ops.version(grant, registry.binding(task)) if task and matched else '',
                monitor=ops.unit_state(ops.MONITOR), paused=bool(state.get('paused')),
                stock=STATUS.get(state.get('last_status'), '等待首次检查'),
                free=state.get('free_gpus') if state.get('last_status') in ('available', 'unavailable') else None,
                checked=state.get('last_check'), errors=state.get('errors', 0),
                authFailed=state.get('last_status') == 'auth_failed' or (running and phase == 'waiting_auth'),
                worker=worker, active=running, blocked=blocked, matched=matched,
                phase=sm.PHASES.get(phase, '状态未知') if live else None,
                when=grant.get('not_before') if live else None,
                price=grant.get('max_total_hourly_price_cny') if live else None,
                bound=grant.get('last_hourly_upper_bound_cny') if live else None,
                attempts=grant.get('start_attempts_used', 0) if live else 0,
                last=grant.get('last_check') if live else None,
                readErrors=grant.get('read_errors', 0) if live else 0,
                sequence=grant.get('authorization_sequence', 0))


def local_action(data):
    payload = json.dumps(data, ensure_ascii=False).encode() + b'\n'
    if len(payload) > ops.LIMIT:
        abort(413)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(125)
        sock.connect(ops.SOCKET)
        sock.sendall(payload)
        sock.shutdown(socket.SHUT_WR)
        with sock.makefile('rb') as f:
            return json.loads(f.readline(ops.LIMIT))


@app.post(BASE + 'api/<op>')
def api(op):
    sid = request.cookies.get(COOKIE)
    session = sessions.get(sid)
    if (not session or not equal(request.headers.get('X-Session', ''), session['csrf'])
            or not equal(session['address'], login_address())):
        abort(401)
    if op == 'logout':
        del sessions[sid]
        response = jsonify(ok=True)
        response.delete_cookie(COOKIE, path=BASE, secure=True, httponly=True, samesite='Strict')
        return response
    if op == 'history':
        return jsonify(start_history())
    if op == 'status':
        return jsonify(snapshot())
    if op == 'control':
        action = 'resume' if load_state(ops.STATE).get('paused') else 'pause'
        return jsonify(url=email_control.mailto_link(action, email_control.read_control_config()))
    if op == 'instance':
        limit('query', 6, 60)
        try:
            cfg = load_state(ops.CONFIG)
            row = registry.find(cfg, request.json.get('instance'))
            if not row or row.get('issue'):
                return jsonify(message='请先选择已核验实例。'), 409
            machine = registry.binding(row)
            record = sm.CloudAPI(cfg).instance(machine['instance_id'])
            if (record.get('machineId') != machine['machine_id'] or record.get('deleted') != 0
                    or (record.get('machine') or {}).get('gpuName') != machine['gpu_model']):
                raise ProbeError('binding mismatch')
            status = {'stop': '已关机', 'running': '运行中', 'starting': '开机中',
                      'stopping': '关机中'}.get(record.get('status'), '未知状态')
            return jsonify(status='操作进行中' if record.get('isPending') else status)
        except AuthenticationError:
            return jsonify(message='实例接口认证失败，请更新 Token。'), 409
        except ProbeError:
            return jsonify(message='只读核验未通过，无法确定实例状态。'), 409
    if op in ('arm', 'cancel', 'token', 'save', 'delete'):
        if op in ('save','delete'):
            limit('edits', 30, 60)
        else:
            limit('actions', 8, 60)
        result = local_action({**request.json, 'action': op})
        return jsonify(result), 200 if result['ok'] else 409
    abort(404)

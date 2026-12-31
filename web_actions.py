"""Local operations for the dashboard. No HTTP, arbitrary commands or platform writes here."""
import hashlib
import json
import re
import subprocess
import sys

import start_monitor as sm
import instance_queue as registry
import update_token as tokens
from gpushare_monitor import AuthenticationError, ProbeError, load_state, process_lock, save_state

MONITOR = 'gpushare-monitor.service'
CONFIG = sm.ROOT / 'config.json'
ENV = sm.ROOT / '.env'
STATE = sm.ROOT / 'state/state.json'
SOCKET = '/run/gpushare-web-action.sock'
LIMIT = 16384


class Refused(Exception):
    """Only fixed, locally generated messages may be returned to the browser."""


def target(instance=None):
    cfg = load_state(CONFIG)
    row = registry.find(cfg, instance) if instance else (None if cfg.get('queue_empty') else cfg['target'])
    if not row or row.get('issue'):
        raise Refused('请选择已核验的实例。')
    return registry.binding(row)


def check_revision(data, cfg):
    if data.get('revision') != registry.revision(cfg):
        raise Refused('队列已在其他页面更新，请刷新后再操作。')


def edit_queue(data):
    cfg = load_state(CONFIG)
    check_revision(data, cfg)
    expected = {'action', 'revision', 'previous'}
    if data['action'] == 'save':
        expected.update(('instance', 'machine', 'queued', 'alias'))
    if set(data) != expected:
        raise Refused('请核对实例编辑字段。')
    def protect():
        grant = load_state(sm.GRANT)
        if ((active(grant) or uncertain(grant)) and
                grant.get('instance_id') in (data['previous'], data.get('instance','').strip())):
            raise Refused('该实例有开机授权或请求待确认，暂不能编辑或删除。')
    protect()
    sm.refresh_environment(ENV)
    updated, message = registry.edit(cfg, data)
    protect()
    check_revision(data, load_state(CONFIG))
    save_state(CONFIG, updated)
    return message


def version(grant, machine):
    # Bind the confirmation to the exact target and grant, not to heartbeat fields.
    values = [machine, grant.get('authorization_id'), grant.get('authorization_sequence'),
              grant.get('not_before'), grant.get('max_total_hourly_price_cny')]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def active(grant):
    return bool(grant.get('automatic_executor_enabled') and not grant.get('authorization_consumed'))


def uncertain(grant):
    return bool(grant.get('pending_request') or grant.get('phase') in
                ('dispatching', 'verifying', 'blocked_uncertain'))


def unit_state(name):
    return subprocess.check_output(['systemctl', 'show', name, '-p', 'ActiveState', '--value'],
                                   stderr=subprocess.DEVNULL, text=True, timeout=5).strip()


def control(verb, unit):
    path = sm.ROOT / ('one_time_start.py' if unit == sm.SERVICE else 'gpushare_monitor.py')
    command = subprocess.check_output(['systemctl', 'show', unit, '-p', 'ExecStart', '--value'],
                                      text=True, timeout=5)
    if str(path) not in command:
        raise Refused('服务路径与当前项目不一致，已拒绝操作。')
    subprocess.run(['sudo', '-n', 'systemctl', verb, unit], check=True, timeout=50,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def check_grant(data, machine, cancelling):
    grant = load_state(sm.GRANT)
    if (version(grant, machine) != data.get('version') or target(machine['instance_id']) != machine
            or uncertain(grant) or active(grant) != cancelling):
        raise Refused('任务状态已变化或有请求待确认，请刷新页面核对。')
    if cancelling and any(grant.get(k) != v for k, v in machine.items()):
        raise Refused('任务目标与当前实例不一致，已拒绝取消。')
    return grant


def arm(data):
    cfg = load_state(CONFIG)
    fields = {'action', 'version', 'confirm', 'when', 'price'}
    if 'instance' in data or cfg.get('queue_revision'):
        fields.update(('instance','revision'))
        check_revision(data, cfg)
        if not data.get('instance'):
            raise Refused('请先选择实例。')
    machine = target(data.get('instance'))
    check_grant(data, machine, False)
    if (set(data) != fields
            or data['confirm'] != 'START' or not re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,2})?', data['price'])):
        raise Refused('请核对价格并输入 START。')
    try:
        plan = sm.validate_plan(dict(machine, not_before=sm.parse_start(data['when']),
                                     max_total_hourly_price_cny=data['price']))
    except (ValueError, sm.SafetyError):
        raise Refused('请填写有效的未来北京时间和正数费用上限。') from None
    sm.refresh_environment(ENV)
    row = registry.find(cfg, plan['instance_id'])
    promote = not row['queued']
    candidate = registry.replace(cfg, plan['instance_id'], dict(row, queued=True)) if promote else cfg
    selected = sm.selected_config(candidate, plan)
    sm.identity(sm.CloudAPI(selected).instance(plan['instance_id']), plan)
    if unit_state(sm.SERVICE) != 'inactive' or unit_state(sm.TIMER) not in ('inactive', 'failed'):
        raise Refused('原服务仍在执行或收尾，请稍后刷新。')
    if subprocess.run(['systemctl', 'is-enabled', '--quiet', sm.SERVICE]).returncode:
        raise Refused('开机服务未启用，请先检查服务器配置。')
    # Never stop the old worker to make room for a new task.
    with process_lock(sm.GRANT):
        old = check_grant(data, machine, False)
        if old:
            archive = sm.GRANT.parent / 'authorization-history' / (
                sm.utcnow().strftime('%Y%m%dT%H%M%S%fZ') + '-previous.json')
            save_state(archive, old)
        new = sm.build_grant(plan, old, fit_on_start=True)
        if load_state(CONFIG) != cfg:
            raise Refused('队列已更新，请刷新后再操作。')
        if promote:
            save_state(CONFIG, candidate)
        try:
            save_state(sm.GRANT, new)
        except Exception:
            if promote:
                save_state(CONFIG, cfg)
            raise
    try:
        control('start', sm.SERVICE)
    except Exception:
        # Roll back only an untouched authorization. Never erase a submitted request.
        with process_lock(sm.GRANT):
            if load_state(sm.GRANT) == new:
                save_state(sm.GRANT, dict(new, automatic_executor_enabled=False, phase='cancelled'))
                if promote and load_state(CONFIG) == candidate:
                    save_state(CONFIG, cfg)
                raise Refused('服务启动失败，新授权已撤销。') from None
        raise Refused('任务状态已变化，请刷新核对，切勿重复授权。') from None
    return '已交给后台执行，关闭网页不影响任务。'


def cancel(data):
    if set(data) != {'action', 'version', 'confirm'} or data['confirm'] != 'CANCEL':
        raise Refused('请输入 CANCEL 确认取消。')
    machine = target(load_state(sm.GRANT).get('instance_id'))
    check_grant(data, machine, True)
    was_running = unit_state(sm.SERVICE) == 'active'
    if was_running:
        control('stop', sm.SERVICE)
    try:
        with process_lock(sm.GRANT):
            old = check_grant(data, machine, True)
            save_state(sm.GRANT, dict(old, automatic_executor_enabled=False, phase='cancelled'))
    except Exception:
        if was_running:
            control('start', sm.SERVICE)
        raise
    return '已取消本次本地授权。实例和库存监控均未变动。'


def update(data):
    if set(data) != {'action', 'token'}:
        raise Refused('请只提交一行 Authorization。')
    try:
        tokens.update(ENV, CONFIG, data['token'])
    except tokens.TokenFormatError:
        raise Refused('格式无效，请粘贴单行 Authorization 或 Token。') from None
    except (tokens.UpdateConfigError, tokens.SaveError):
        raise Refused('请检查本地配置与写入权限。旧凭据未替换。') from None
    except (ProbeError, ValueError, OSError, tokens.HTTPException) as error:
        raise Refused(tokens.probe_message(error) + '旧凭据未替换。') from None
    try:
        control('restart', MONITOR)
        if unit_state(MONITOR) != 'active':
            raise RuntimeError()
    except Exception:
        raise Refused('Token 已保存，库存服务重载未确认，请检查服务状态。') from None
    return '市场和实例验证通过，Token 已保存。库存服务已重启，开机授权不变。'


def execute(data):
    if type(data) is not dict or any(type(v) is not str for v in data.values()):
        raise Refused('无效请求。')
    action = {'arm': arm, 'cancel': cancel, 'token': update, 'save': edit_queue, 'delete': edit_queue}.get(data.get('action'))
    if not action:
        raise Refused('未知操作。')
    try:
        with process_lock(sm.ROOT / 'state/web-action'):
            return action(data)
    except registry.InvalidBinding as exc:
        raise Refused(str(exc)) from None
    except AuthenticationError:
        raise Refused('认证失败，请先更新 Token。') from None
    except ProbeError:
        raise Refused('只读核验未通过，请检查实例绑定和接口状态。') from None


if __name__ == '__main__':
    try:
        line = sys.stdin.buffer.readline(LIMIT + 1)
        if len(line) > LIMIT or not line.endswith(b'\n'):
            raise Refused('请求过大或不完整。')
        message = execute(json.loads(line))
        result = {'ok': True, 'message': message}
    except Refused as exc:
        result = {'ok': False, 'message': str(exc)}
    except Exception:
        result = {'ok': False, 'message': '操作未确认，请刷新核对状态，勿重复提交。'}
    print(json.dumps(result))

#!/usr/bin/env python3
"""交互配置、授权和跟随一次性开机任务；不自动登录，不创建实例。"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

from gpushare_monitor import AuthenticationError, ProbeError, load_state, process_lock, save_state
from one_time_start import (CloudAPI, FIT_ON_START, START_FIELDS, SafetyError, identity, number,
                           refresh_environment, selected_config,
                           timestamp, utcnow)

ROOT = Path(__file__).resolve().parent
PLAN = ROOT / 'state/start-plan.json'
GRANT = ROOT / 'state/one-time-start-authorization.json'
SERVICE = 'gpushare-one-time-start.service'
TIMER = 'gpushare-one-time-start.timer'
BJT = ZoneInfo('Asia/Shanghai')
PHASES = {
    'armed': '已授权，等待检查', 'waiting_time': '等待开始时间',
    'waiting_capacity': '等待符合条件的空闲 GPU', 'waiting_price': '价格超过授权上限',
    'waiting_stopped': '等待实例关机且无进行中的操作',
    'waiting_storage': '临时存储条件未满足，继续等待',
    'waiting_monitor_resume': '邮件监控已暂停', 'waiting_auth': 'Token 已失效，等待更新',
    'verifying': '已提交开机，仅查询确认结果', 'dispatching': '已保留开机请求',
    'succeeded': '已确认开机成功，本次授权失效',
    'external_start': '检测到其他途径开机，已结束本次授权',
    'blocked_safety': '安全检查未通过，请查看日志',
    'blocked_uncertain': '请求结果无法确认，已禁止重发',
    'read_failure': '读取失败，正在退避重试', 'cancelled': '本地授权已取消',
}


def parse_start(value, now=None):
    now = now or utcnow()
    if value.strip().lower() in ('now', '现在'):
        return now.astimezone(timezone.utc).isoformat(timespec='seconds')
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?', value.strip()):
        raise ValueError('时间格式：YYYY-MM-DD HH:MM[:SS]，北京时间；立即开始输入 now。')
    try:
        result = datetime.fromisoformat(value.strip()).replace(tzinfo=BJT)
    except ValueError:
        raise ValueError('日期或时间无效。格式：YYYY-MM-DD HH:MM[:SS]。') from None
    if result <= now:
        raise ValueError('开始时间已过去；立即开始请输入 now。')
    return result.astimezone(timezone.utc).isoformat(timespec='seconds')


def validate_plan(plan):
    if not isinstance(plan, dict):
        raise ValueError('计划必须为 JSON 对象。')
    fields = {'instance_id', 'machine_id', 'gpu_model', 'gpu_count', 'not_before',
              'max_total_hourly_price_cny'}
    if set(plan) - fields:
        raise ValueError('存在未知计划字段，请对照 start-plan.example.json。')
    if not re.fullmatch(r'I[A-Za-z0-9]+', plan.get('instance_id', '')):
        raise ValueError('请填写有效的已有实例 ID。')
    if not re.fullmatch(r'MACH[A-Za-z0-9]+', plan.get('machine_id', '')):
        raise ValueError('请填写有效机器 ID。')
    if not isinstance(plan.get('gpu_model'), str) or not plan['gpu_model'].strip():
        raise ValueError('GPU 型号不能为空。')
    if type(plan.get('gpu_count')) is not int or plan['gpu_count'] != 1:
        raise ValueError('当前开机执行器仅支持 1 张 GPU 的已有实例。')
    timestamp(plan.get('not_before'))
    if number(plan.get('max_total_hourly_price_cny')) <= 0:
        raise ValueError('价格必须为正数，单位元/小时。')
    return plan


def build_grant(plan, previous=None, now=None, *, fit_on_start=False):
    validate_plan(plan)
    previous = previous or {}
    now = now or utcnow()
    storage_rules = ({
        'storage_policy': FIT_ON_START,
        'allowed_start_payload_fields': [*START_FIELDS, 'tmpQuota'],
        'prohibit_retention_changes': True,
    } if fit_on_start else {
        'allowed_start_payload_fields': list(START_FIELDS),
        'prohibit_storage_quota_retention_changes': True,
    })
    return {**plan, **storage_rules, 'version': 1,
            'authorization_id': secrets.token_hex(16),
            'authorization_sequence': previous.get('authorization_sequence', 0) + 1,
            'recorded_at': now.isoformat(timespec='seconds'),
            'armed_at': now.isoformat(timespec='seconds'),
            'allowed_action': 'start_existing_instance_only',
            'max_successful_starts': 1, 'successful_starts': 0,
            'start_attempts_used': 0, 'authorization_consumed': False,
            'automatic_executor_enabled': True, 'pending_request': False,
            'phase': 'armed', 'timer_timezone': 'Asia/Shanghai',
            'reserve_before_start_request': True,
            'retry_after_uncertain_result': False}


def summary(plan):
    when = timestamp(plan['not_before']).astimezone(BJT).strftime('%Y-%m-%d %H:%M:%S')
    print(f"实例：{plan['instance_id']}\n机器：{plan['machine_id']}\n"
          f"GPU：{plan['gpu_model']} × {plan['gpu_count']}\n"
          f"开始监控：{when} 北京时间\n"
          f"总费用上限：{plan['max_total_hourly_price_cny']} 元/小时（GPU + 存储的保守估算）\n"
          '条件：机器可租空闲 GPU 足够、实例已关机、费用不超限；成功一次授权失效。')
    print('优先保留原临时存储配额。原配额不足时，仅在能覆盖全部已用数据时，'
          '随开机请求接受网页计算的较小配额（tmpQuota）。不清理数据，不修改保留期限。')


def ask(prompt, default=''):
    value = input(f'{prompt}' + (f' [{default}]' if default else '') + '：').strip()
    return value or default


def configure():
    old = load_state(PLAN)
    previous = load_state(GRANT)
    plan = {}
    for field, label in (('instance_id', '已有实例 ID'), ('machine_id', '机器 ID'),
                         ('gpu_model', 'GPU 型号')):
        plan[field] = ask(label, old.get(field, previous.get(field, '')))
    plan['gpu_count'] = 1
    while True:
        try:
            print('开始时间格式：YYYY-MM-DD HH:MM[:SS]，北京时间；立即开始输入 now。')
            plan['not_before'] = parse_start(ask('开始时间', 'now'))
            break
        except ValueError as error:
            print(error)
    while True:
        try:
            value = ask('总费用上限，单位元/小时', old.get('max_total_hourly_price_cny', '3.00'))
            if number(value) <= 0:
                raise ValueError()
            plan['max_total_hourly_price_cny'] = str(number(value))
            break
        except (ValueError, SafetyError):
            print('请输入大于 0 的金额，例如 3.00；包含 GPU 和存储费用。')
    validate_plan(plan)
    save_state(PLAN, plan)
    print(f'计划已保存（权限 600）：{PLAN}')
    summary(plan)
    return plan


def systemctl(*arguments):
    # Do not stop or replace an unrelated service that happens to share a name.
    result = subprocess.run(['systemctl', 'show', SERVICE, '--property=ExecStart', '--value'],
                            check=True, capture_output=True, text=True)
    if str(ROOT / 'one_time_start.py') not in result.stdout:
        raise ValueError('专用 systemd 服务未安装或指向其他项目；请按 AUTO_START.md 安装。')
    # Current installations only have the worker. Older ones also have a timer.
    if TIMER in arguments:
        timer = subprocess.run(['systemctl', 'show', TIMER, '--property=LoadState', '--value'],
                               check=True, capture_output=True, text=True)
        if timer.stdout.strip() == 'not-found':
            arguments = tuple(arg for arg in arguments if arg != TIMER)
    cmd = ['systemctl', *arguments]
    if os.geteuid() != 0:
        cmd.insert(0, 'sudo')
    subprocess.run(cmd, check=True)


def replace_grant(plan, replace=False, grant_path=GRANT, *, fit_on_start=False):
    """Caller must stop only the dedicated worker first; lock prevents competitors."""
    with process_lock(str(grant_path)):
        previous = load_state(grant_path)
        if previous.get('pending_request'):
            raise ValueError('旧任务有结果未确认的开机请求，禁止覆盖或取消；请先只读核实。')
        active = previous.get('automatic_executor_enabled') and not previous.get('authorization_consumed')
        if active and not replace:
            raise ValueError('已有有效授权。请用 watch 跟随；明确替换需 arm --replace。')
        if previous:
            archive = Path(grant_path).parent / 'authorization-history' / (
                utcnow().strftime('%Y%m%dT%H%M%S%fZ') + '-previous.json')
            save_state(archive, previous)
        result = build_grant(plan, previous, fit_on_start=fit_on_start)
        save_state(grant_path, result)
        return result


def arm(plan, replace=False):
    validate_plan(plan)
    summary(plan)
    if timestamp(plan['not_before']) <= utcnow():
        print('计划开始时间已到：授权后立即开始检查。')
    previous = load_state(GRANT)
    if previous.get('pending_request'):
        raise ValueError('旧开机请求尚未确认，禁止重新授权。')
    if (previous.get('automatic_executor_enabled') and not previous.get('authorization_consumed')
            and not replace):
        raise ValueError('当前授权仍在执行，未改动。使用 watch；替换请运行 arm --replace。')
    # Verify identity read-only, including when the scheduled monitoring time is later.
    refresh_environment(ROOT / '.env')
    cfg = selected_config(load_state(ROOT / 'config.json'), plan)
    record = CloudAPI(cfg).instance(plan['instance_id'])
    try:
        identity(record, plan)
    except SafetyError as error:
        reason = str(error)
        prefix = 'instance_configuration_does_not_match_authorization: '
        if reason.startswith(prefix):
            raise ValueError('只读实例核验未通过，不匹配字段：' + reason[len(prefix):]
                             + '。未建立新授权；原任务未改动。') from None
        raise
    print(f"只读核验通过，当前实例状态：{record.get('status')}。")
    if replace:
        print('将废止旧的未使用授权，保存历史后建立一次新授权。')
    print('输入 START 表示按上述条件授权开机一次，包括空间不足时接受能容纳现有数据的较小配额。')
    if input('确认：').strip() != 'START':
        print('未授权，原任务保持不变。')
        return False
    # Stop before taking the worker's lifetime lock. On an overwrite race, restore
    # the old worker so pending requests continue to be reconciled by GET only.
    systemctl('stop', TIMER, SERVICE)
    try:
        replace_grant(plan, replace=replace, fit_on_start=True)
    except Exception:
        systemctl('start', SERVICE)
        raise
    systemctl('enable', '--now', SERVICE)
    print('任务已交给 systemd，支持服务器重启后继续、异常重启；断开终端仍会运行。')
    return True


def show_status(state=None):
    state = load_state(GRANT) if state is None else state
    if not state:
        print('尚无一次性开机任务。')
        return
    print(f"状态：{PHASES.get(state.get('phase'), state.get('phase', '未知'))}；"
          f"自动开机请求 {state.get('start_attempts_used', 0)} 次；"
          f"自动开机成功 {state.get('successful_starts', 0)} 次；"
          f"授权{'已失效' if state.get('authorization_consumed') else '未消耗'}。")
    if state.get('phase') == 'waiting_storage' and state.get('storage_wait_detail'):
        print(state['storage_wait_detail'])
    if state.get('phase') in ('dispatching', 'verifying', 'succeeded') and state.get('start_storage'):
        details = state['start_storage']
        print(f"原临时存储配额 {details['original_gib']} GiB，本次开机请求 {details['requested_gib']} GiB。")
        if state['phase'] == 'succeeded':
            print(f"平台返回的配额为 {details.get('actual_gib', '未知')} GiB。")
            if not details.get('check_ok'):
                print('配额或用量与预期不符，请在平台核对。')
    if state.get('phase') == 'external_start':
        print('平台开机时间为' + timestamp(state['external_started_at']).astimezone(BJT).strftime('%Y-%m-%d %H:%M:%S 北京时间'))
    if state.get('last_check'):
        print('最近检查：' + timestamp(state['last_check']).astimezone(BJT).strftime('%Y-%m-%d %H:%M:%S 北京时间'))


def run_token_update():
    # No credential in arguments, environment overrides, logs, plan or grant.
    return subprocess.run([sys.executable, str(ROOT / 'update_token.py')], cwd=ROOT).returncode


def watch(poll_seconds=3):
    if not sys.stdin.isatty():
        raise ValueError('watch 需要交互终端；后台任务会发邮件提醒，不能弹出输入框。')
    print('正在跟随后台任务；Token 失效时自动进入隐藏更新提示。Ctrl+C 只退出跟随。')
    last = None
    next_prompt = 0
    while True:
        state = load_state(GRANT)
        if not state:
            show_status(state)
            return
        marker = (state.get('authorization_id'), state.get('phase'), state.get('start_attempts_used'))
        if marker != last:
            show_status(state)
            last = marker
        if state.get('phase') == 'waiting_auth' and time.monotonic() >= next_prompt:
            run_token_update()
            next_prompt = time.monotonic() + 60
            print('继续跟随；更新有效时后台任务自动重新核验。')
        if state.get('authorization_consumed') or not state.get('automatic_executor_enabled'):
            return
        time.sleep(poll_seconds)


def cancel():
    state = load_state(GRANT)
    if state.get('pending_request'):
        raise ValueError('已有请求待确认；不执行取消，请先只读核实。')
    systemctl('stop', TIMER, SERVICE)
    try:
        with process_lock(str(GRANT)):
            state = load_state(GRANT)
            if state.get('pending_request'):
                raise ValueError('停止前已有请求提交，恢复只读确认，未取消。')
            if state:
                state.update(automatic_executor_enabled=False, phase='cancelled')
                save_state(GRANT, state)
    except Exception:
        systemctl('start', SERVICE)
        raise
    print('已取消本地开机授权；没有关机或修改平台设置。原库存邮件监控继续运行。')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', nargs='?', default='wizard',
                        choices=['wizard', 'configure', 'arm', 'watch', 'status', 'cancel'])
    parser.add_argument('--replace', action='store_true', help='明确替换旧的未使用授权，仍需输入 START')
    parser.add_argument('--detach', action='store_true', help='授权后退出；不跟随终端，不影响后台运行')
    args = parser.parse_args(argv)
    if args.command in ('wizard', 'configure', 'arm', 'watch') and not sys.stdin.isatty():
        parser.error('请在服务器交互终端运行。')
    try:
        if args.command == 'status':
            show_status()
        elif args.command == 'cancel':
            cancel()
        elif args.command == 'watch':
            watch()
        else:
            plan = configure() if args.command in ('wizard', 'configure') else validate_plan(load_state(PLAN))
            if args.command != 'configure':
                while True:
                    try:
                        armed = arm(plan, replace=args.replace)
                        break
                    except AuthenticationError:
                        print('只读身份核验发现 Token 失效，进入现有更新脚本。')
                        if run_token_update() != 0:
                            return 1
                if armed and not args.detach:
                    watch()
    except (EOFError, KeyboardInterrupt):
        print('\n已退出终端交互；已交给 systemd 的任务保持运行。')
        return 0
    except (ValueError, OSError, RuntimeError, KeyError, ProbeError, subprocess.CalledProcessError) as error:
        # Do not print external exception bodies or environment contents.
        message = str(error) if isinstance(error, (ValueError, SafetyError)) else type(error).__name__
        print('操作未完成：' + message, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

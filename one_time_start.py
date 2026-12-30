#!/usr/bin/env python3
"""Explicitly authorized, timed, single-success start of one existing instance.

Separate from the read-only monitor. A durable reservation precedes every write;
unknown outcomes are reconciled by reads and never blindly retried.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
import json
import logging
import os
from pathlib import Path
import random
import re
import shlex
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener
from zoneinfo import ZoneInfo

from gpushare_monitor import (
    AuthenticationError, MAX_RESPONSE, NoRedirect, NotListed, ProbeError,
    env_headers, evaluate_market, fetch_json, fetch_one_json, load_state,
    process_lock, save_state, send_mail, target_configs, validate,
)

LOG = logging.getLogger('gpushare_one_time_start')
BASE = 'https://api.gpushare.com'
GIB = Decimal(1073741824)
COMPLETED = {'succeeded', 'external_start'}
FIT_ON_START = 'fit_existing_data_on_start'
START_FIELDS = ('instanceId', 'skuName', 'actionName')


class SafetyError(ProbeError):
    pass


class NoCapacity(ProbeError):
    pass


def utcnow():
    return datetime.now(timezone.utc)


def timestamp(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None:
            raise ValueError()
        return result
    except (AttributeError, TypeError, ValueError):
        raise SafetyError('invalid_timestamp') from None


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise SafetyError('unknown_numeric_value')
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise SafetyError('unknown_numeric_value') from None
    if not result.is_finite() or result < 0:
        raise SafetyError('invalid_numeric_value')
    return result


def storage_count(value):
    """Quota units and byte counts must be exact nonnegative integers."""
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,20}', value):
        return int(value)
    raise SafetyError('invalid_storage_measurement')


@dataclass(frozen=True)
class StorageFit:
    """The console's proposed /hy-tmp capacity for one stopped instance."""
    instance_id: str
    original_gib: int
    used_bytes: int
    available_bytes: int
    free_gib: int

    @classmethod
    def read(cls, instance, storage):
        free = storage_count(storage.get('freeTmpSize'))
        if ('freeTmpSizeByte' in storage
                and storage_count(storage['freeTmpSizeByte']) != free * GIB):
            raise SafetyError('inconsistent_free_storage')
        return cls(instance['instanceId'], storage_count(instance.get('tmpQuota')),
                   storage_count(instance.get('usedTmpSize')),
                   storage_count(instance['machine'].get('availTmpQuotaSize')), free)

    @property
    def offered_gib(self):
        # Match the console's floor() without rounding used bytes down first.
        return (self.available_bytes + self.used_bytes) // int(GIB) + self.free_gib

    def start_quota(self, instance_id):
        quota = self.offered_gib
        if (self.instance_id != instance_id or not 0 < quota < self.original_gib
                or quota * GIB < self.used_bytes):
            raise SafetyError('unsafe_start_quota')
        return quota


def permits_fit(grant):
    # A previously approved request was restricted to three fields.
    return (grant.get('storage_policy') == FIT_ON_START
            and not grant.get('prohibit_storage_quota_retention_changes', False)
            and grant.get('allowed_start_payload_fields') == [*START_FIELDS, 'tmpQuota'])


def refresh_environment(path):
    path = Path(path)
    if path.stat().st_mode & 0o077:
        raise SafetyError('env_permissions_must_be_600')
    values = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip().removeprefix('export ')
        if not line or line.startswith('#'):
            continue
        key, sep, raw = line.partition('=')
        key = key.strip()
        if not sep or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
            raise SafetyError('invalid_env_assignment')
        parts = shlex.split(raw, comments=True)
        if len(parts) > 1:
            raise SafetyError('env_values_with_spaces_must_be_quoted')
        values[key] = parts[0] if parts else ''
    def relevant(key):
        return key.startswith(('GPUSHARE_', 'SMTP_', 'IMAP_', 'CONTROL_')) or key == 'MAIL_APP_PASSWORD_ENV'
    for key in list(os.environ):
        if relevant(key):
            os.environ.pop(key)
    os.environ.update({k: v for k, v in values.items() if relevant(k)})


def selected_config(cfg, grant):
    validate(cfg)
    matches = [c for c in target_configs(cfg)
               if c['target'].get('match_mode') == 'machine'
               and c['target'].get('machine_id') == grant['machine_id']
               and c['target']['gpu_model'] == grant['gpu_model']
               and c['target']['gpu_count'] == grant['gpu_count']]
    if len(matches) > 1:
        matches = [c for c in matches if c['target'].get('instance_id') == grant.get('instance_id')]
    if len(matches) != 1 or matches[0]['source'].get('kind') != 'gpushare_market':
        raise SafetyError('authorized_target_not_in_monitor_config')
    # Several instances can share a host. Keep read-only reconciliation and
    # completed notifications possible after switching the bound instance.
    bound_id = matches[0]['target'].get('instance_id')
    if (bound_id and bound_id != grant.get('instance_id')
            and not grant.get('pending_request') and not grant.get('authorization_consumed')):
        raise SafetyError('开机计划的实例 ID 与监控目标不一致，已阻止开机')
    return matches[0]


class CloudAPI:
    def __init__(self, cfg):
        self.cfg = cfg

    def read(self, path, params=None):
        if path not in ('/app/api/instance/list', '/app/api/storage/size'):
            raise SafetyError('read_endpoint_not_allowed')
        data = fetch_one_json({**self.cfg['source'], 'method': 'GET',
            'url': BASE + path + ('?' + urlencode(params) if params else '')})
        if not isinstance(data, dict):
            raise ProbeError('invalid_read_response')
        if data.get('status') in (401, 403, '401', '403', 20013, '20013'):
            raise AuthenticationError('read_authentication_rejected')
        if data.get('status') not in (0, '0') or not isinstance(data.get('data'), dict):
            raise ProbeError('read_business_failure')
        return data['data']

    def instance(self, instance_id):
        body = self.read('/app/api/instance/list', {'pn': 1, 'ps': 10, 'keyword': instance_id})
        rows = body.get('list')
        if not isinstance(rows, list):
            raise ProbeError('invalid_instance_list')
        matches = [r for r in rows if isinstance(r, dict) and r.get('instanceId') == instance_id]
        if len(matches) != 1:
            raise SafetyError('exact_instance_missing_or_duplicated')
        return matches[0]

    def market(self):
        return fetch_json(self.cfg['source'])

    def storage(self):
        return self.read('/app/api/storage/size')

    def start(self, instance_id, *, storage_fit=None):
        if not re.fullmatch(r'I[A-Za-z0-9]+', instance_id):
            raise SafetyError('invalid_single_instance_id')
        # No arbitrary quota or secondary storage operation. Only a verified
        # console offer may accompany the single existing-instance start.
        payload = {'instanceId': instance_id, 'skuName': 'payg', 'actionName': 'renew'}
        if storage_fit is not None:
            if type(storage_fit) is not StorageFit:
                raise SafetyError('invalid_storage_offer')
            payload['tmpQuota'] = storage_fit.start_quota(instance_id)
        headers = env_headers(self.cfg['source'])
        headers['Content-Type'] = 'application/json'
        request = Request(BASE + '/app/api/instance/manage',
                          data=json.dumps(payload).encode(), headers=headers, method='PUT')
        try:
            with build_opener(NoRedirect()).open(request, timeout=15) as response:
                raw = response.read(MAX_RESPONSE + 1)
        except HTTPError as error:
            if error.code in (401, 403):
                raise AuthenticationError('start_authentication_rejected') from None
            raise ProbeError('start_http_outcome_uncertain') from None
        except (URLError, TimeoutError, OSError):
            raise ProbeError('start_network_outcome_uncertain') from None
        if len(raw) > MAX_RESPONSE:
            raise ProbeError('start_response_too_large')
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ProbeError('start_response_unreadable') from None
        if not isinstance(data, dict):
            raise ProbeError('start_response_unknown')
        if data.get('status') in (401, 403, '401', '403', 20013, '20013'):
            raise AuthenticationError('start_authentication_rejected')
        if data.get('status') in (2003, '2003'):
            raise NoCapacity('server_rejected_no_capacity')
        if data.get('status') not in (0, '0'):
            raise ProbeError('start_business_outcome_uncertain')
        # A successful submission is NOT proof of running; verify with subsequent GETs.


def identity(instance, grant):
    machine = instance.get('machine')
    if not isinstance(machine, dict):
        raise SafetyError('missing_instance_machine')
    checks = (
        ('instanceId', instance.get('instanceId') == grant['instance_id']),
        ('machineId', instance.get('machineId') == grant['machine_id']),
        ('machine.gpuName', machine.get('gpuName') == grant['gpu_model']),
        ('unit', type(instance.get('unit')) is int and instance['unit'] == grant['gpu_count']),
        ('skuName/status', instance.get('skuName') == 'payg' or
         (instance.get('skuName') == 'card_less' and instance.get('status') == 'stop')),
        ('payType', instance.get('payType') == 'postpaid'),
        ('machine.vmType', machine.get('vmType') == 'docker'),
        ('deleted', instance.get('deleted') in (False, 0)),
        ('netdisk', not instance.get('netdisk')),
        ('netdiskMachine', not instance.get('netdiskMachine')),
        ('modelsMachine', not instance.get('modelsMachine')),
        ('machine.modelsMachine', not machine.get('modelsMachine')),
    )
    mismatches = [field for field, passed in checks if not passed]
    if mismatches:
        # Field names are fixed locally: never log raw responses or credentials.
        raise SafetyError('instance_configuration_does_not_match_authorization: '
                          + ', '.join(mismatches))


def hourly_upper_bound(instance, market_row, storage):
    try:
        sku = instance['skuInfo']
        sku = json.loads(sku) if isinstance(sku, str) else sku
        if not isinstance(sku, dict) or number(sku.get('payPeriod')) != 3600:
            raise SafetyError('hourly_billing_unverified')
        if (sku.get('skuName') != instance.get('skuName')
                or sku.get('skuName') not in ('payg', 'card_less')
                or sku.get('payType') != 'postpaid'):
            raise SafetyError('hourly_billing_unverified')
        payg = [s for s in market_row['skuList'] if isinstance(s, dict) and s.get('skuName') == 'payg']
        if len(payg) != 1:
            raise SafetyError('ambiguous_hourly_sku')
        gpu = max(max(number(instance['price']), number(sku['price']), number(payg[0]['price']))
                  * number(instance['unit']), number(instance['originAmount']))
        # Deliberately ignore member discounts and free tmp allowance. Charging the
        # entire existing tmp allocation is a conservative bound for instance+tmp.
        tmp = number(instance['tmpQuota']) * number(storage['tmpStoragePrice'])
        number(storage['freeTmpSize'])
        return (gpu + tmp).quantize(Decimal('0.000001'), rounding=ROUND_CEILING)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise SafetyError('total_hourly_price_unverified') from None


def started_elsewhere(instance, grant, now):
    """Only a confirmed GPU start within this grant's active window counts."""
    if (grant.get('pending_request') or instance.get('status') != 'running'
            or instance.get('isPending') != 0 or instance.get('actionStatus') != 'success'
            or not grant.get('armed_at') or not instance.get('lastStartTime')):
        return False
    lower_bound = max(timestamp(grant['not_before']), timestamp(grant['armed_at']))
    return lower_bound < timestamp(instance['lastStartTime']) <= now


def snapshot(api, cfg, grant, now):
    instance = api.instance(grant['instance_id'])
    identity(instance, grant)
    if started_elsewhere(instance, grant, now):
        return instance, None, 'external_start', None
    if instance.get('status') != 'stop' or instance.get('isPending') != 0:
        return instance, None, 'waiting_stopped', None
    if instance.get('actionStatus') != 'success':
        raise SafetyError('previous_instance_operation_not_successful')
    stopped_at = timestamp(instance.get('lastStopTime'))
    stopped_seconds = (now - stopped_at).total_seconds()
    if 'serverTime' in instance:
        remote_age = (timestamp(instance['serverTime']) - stopped_at).total_seconds()
        if remote_age < 0 or stopped_seconds < 0:
            raise SafetyError('inconsistent_stop_time')
        stopped_seconds = max(stopped_seconds, remote_age)
    retention = number(instance['machine'].get('clearTmpTime', 86400))
    if retention <= 0 or stopped_seconds < 0 or stopped_seconds >= retention:
        raise SafetyError('tmp_preservation_requires_manual_confirmation')
    if number(instance.get('diskUsedRate')) >= 90:
        raise SafetyError('system_disk_needs_manual_attention')
    market = api.market()
    try:
        available, free = evaluate_market(market, cfg['target'])
    except NotListed:
        return instance, None, 'waiting_capacity', None
    if not available:
        return instance, None, 'waiting_capacity', None
    rows = [r for r in market['data']['list'] if r.get('machineId') == grant['machine_id']]
    if len(rows) != 1:
        raise SafetyError('ambiguous_market_machine')
    storage = api.storage()
    fit = StorageFit.read(instance, storage)
    price = hourly_upper_bound(instance, rows[0], storage)
    if price > number(grant['max_total_hourly_price_cny']):
        return instance, price, 'waiting_price', None
    if fit.original_gib * GIB < fit.used_bytes:
        raise SafetyError('current_quota_below_used_bytes')
    if fit.offered_gib >= fit.original_gib:
        return instance, price, 'eligible', None

    if not permits_fit(grant):
        reason = '本次授权仅允许保留原配额。'
    elif stopped_seconds >= 86400:
        # The console switches to a free-quota reset here, even on machines
        # advertising a longer retention period. Never reproduce that reset.
        reason = '关机已满 24 小时，无法确认开机时的可用配额。'
    elif fit.offered_gib <= 0 or fit.offered_gib * GIB < fit.used_bytes:
        reason = '按整 GiB 分配后，空间不足以容纳已用数据。'
    else:
        return instance, price, 'eligible', fit
    required = (fit.original_gib - fit.free_gib) * GIB - fit.used_bytes
    grant['storage_wait_detail'] = (
        f"目标机器有 {free} 张可租空闲 GPU。保留现有 {fit.original_gib} GiB "
        f"临时存储配额预计需要 {required / GIB:.2f} GiB 额外空间，"
        f"机器可分配 {fit.available_bytes / GIB:.2f} GiB，"
        f"还差 {(required - fit.available_bytes) / GIB:.2f} GiB。"
        f"已用 {fit.used_bytes / GIB:.2f} GiB。{reason}本轮未提交开机请求。")
    return instance, price, 'waiting_storage', None


def step(grant, cfg, api, persist, clock=utcnow, monotonic=time.monotonic,
         paused=False, allow_write=True, before_dispatch=lambda: None):
    state = dict(grant)
    if state.get('authorization_consumed'):
        return state, 'external_start' if state.get('phase') == 'external_start' else 'succeeded'
    if not state.get('automatic_executor_enabled'):
        return state, 'inactive'
    if (not re.fullmatch(r'I[A-Za-z0-9]+', state.get('instance_id', ''))
            or type(state.get('gpu_count')) is not int or state['gpu_count'] < 1
            or state.get('allowed_action') != 'start_existing_instance_only'
            or state.get('max_successful_starts') != 1
            or number(state.get('max_total_hourly_price_cny')) <= 0):
        raise SafetyError('invalid_authorization')
    now = clock()
    state.pop('storage_wait_detail', None)
    state['last_check'] = now.isoformat(timespec='seconds')
    if now <= timestamp(state['not_before']):
        state['phase'] = 'waiting_time'
        return state, 'waiting_time'
    if paused:
        state['phase'] = 'waiting_monitor_resume'
        return state, state['phase']
    if state.get('pending_request'):
        instance = api.instance(state['instance_id'])
        identity(instance, state)
        if instance.get('status') == 'running' and instance.get('isPending') == 0:
            state.update(phase='succeeded', authorization_consumed=True,
                         automatic_executor_enabled=False, successful_starts=1,
                         pending_request=False,
                         confirmed_running_at=now.isoformat(timespec='seconds'))
            if 'start_storage' in state:
                # A mismatch after start must never re-enable the paid request.
                details = state['start_storage']
                try:
                    quota = storage_count(instance.get('tmpQuota'))
                    used = storage_count(instance.get('usedTmpSize'))
                    details.update(actual_gib=quota, actual_used_bytes=used)
                    details['check_ok'] = (quota == details['requested_gib']
                                           and quota * GIB >= used >= details['used_bytes'])
                except SafetyError:
                    details['check_ok'] = False
            return state, 'succeeded'
        if (now - timestamp(state['dispatch_at'])).total_seconds() > 600:
            state.update(phase='blocked_uncertain', automatic_executor_enabled=False)
            return state, 'blocked_uncertain'
        state['phase'] = 'verifying'
        return state, 'verifying'
    started = monotonic()
    state.pop('start_storage', None)
    # A manual start can occur before either read. It ends this authorization
    # without counting as a successful request from the worker.
    first = None
    first_fit = None
    for _ in range(2):
        checked_at = now if first is None else clock()
        record, price, decision, fit = snapshot(api, cfg, state, checked_at)
        if price is None:
            state.pop('last_hourly_upper_bound_cny', None)
        else:
            state['last_hourly_upper_bound_cny'] = str(price)
        if decision == 'external_start':
            state.update(authorization_consumed=True, automatic_executor_enabled=False,
                         pending_request=False, external_started_at=record['lastStartTime'],
                         confirmed_running_at=checked_at.isoformat(timespec='seconds'))
        if decision != 'eligible':
            state['phase'] = decision
            return state, decision
        if first is not None:
            if any(first.get(k) != record.get(k) for k in ('tmpQuota', 'imageId', 'lastStopTime')):
                raise SafetyError('instance_changed_during_preflight')
            if (first.get('usedTmpSize') != record.get('usedTmpSize')
                    or (first_fit is None) != (fit is None)
                    or (fit and first_fit.offered_gib != fit.offered_gib)):
                state.update(phase='waiting_storage', storage_wait_detail=(
                    '两次检查的已用空间或可分配配额不一致，本轮未提交开机请求。'))
                return state, 'waiting_storage'
        first = record
        first_fit = fit
    if monotonic() - started > 15:
        raise SafetyError('preflight_snapshot_too_old')
    dispatch_time = clock()
    if dispatch_time <= timestamp(state['not_before']):
        state['phase'] = 'waiting_time'
        return state, 'waiting_time'
    if fit:
        if (not permits_fit(state)
                or (dispatch_time - timestamp(record['lastStopTime'])).total_seconds() >= 86400):
            raise SafetyError('storage_offer_no_longer_valid')
        state['start_storage'] = dict(original_gib=fit.original_gib, used_bytes=fit.used_bytes,
                                      requested_gib=fit.start_quota(state['instance_id']))
    before_dispatch()
    if not allow_write:
        return state, 'eligible_dry_run'
    state.update(phase='dispatching', pending_request=True,
                 dispatch_at=clock().isoformat(timespec='seconds'),
                 start_attempts_used=state.get('start_attempts_used', 0) + 1)
    persist(state)  # MUST complete durably before the only mutating HTTP request.
    try:
        if fit is None:
            api.start(state['instance_id'])
        else:
            api.start(state['instance_id'], storage_fit=fit)
        state['phase'] = 'verifying'
        event = 'verifying'
    except NoCapacity:
        # Official frontend documents business 2003 as a rejected no-card operation.
        state.update(phase='waiting_capacity', pending_request=False)
        event = 'waiting_capacity'
    except AuthenticationError:
        state.update(phase='waiting_auth', pending_request=False)
        event = 'waiting_auth'
    except (ProbeError, OSError, ValueError):
        state['phase'] = 'verifying'
        event = 'request_outcome_uncertain'
    persist(state)
    return state, event


def notify(state, event, now):
    events = COMPLETED | {'waiting_auth', 'waiting_price', 'waiting_storage', 'blocked_safety',
                          'blocked_uncertain', 'request_outcome_uncertain', 'read_failure'}
    if event not in events:
        return
    key = event
    if state.get('last_notice') == key and (now - state.get('last_notice_epoch', 0) < 21600
                                          or event in COMPLETED):
        return
    success = event == 'succeeded'
    subject = '【GPUShare】一次性开机成功，授权已失效' if success else '【GPUShare】一次性开机任务状态提醒'
    body = (f"实例：{state['instance_id']}\n机器：{state['machine_id']}\nGPU：{state['gpu_model']} × {state['gpu_count']}\n"
            f"状态：{event}\n保守小时费用上界：{state.get('last_hourly_upper_bound_cny', '未确认')} 元\n"
            f"授权上限：{state['max_total_hourly_price_cny']} 元/小时；不允许创建、迁移、关机或重启。\n")
    body += ('已确认实例运行；本次授权已失效，不会再次自动开机。' if success else
             '未确认价格或条件时不执行开机；结果不确定时不会重发。请查看该任务服务日志。')
    if event == 'waiting_auth':
        body += '\n请在服务器本地使用 python3 update_token.py 更新 Token；任务会重新读取本地配置。'
    if event == 'waiting_storage':
        subject = '【GPUShare】有空闲 GPU，临时存储条件未满足，本轮未开机'
        body += '\n' + state.get('storage_wait_detail', '临时存储空间不足。')
        body += '\n任务继续等待，不会清空数据或修改保留期限。'
    if success and 'start_storage' in state:
        details = state['start_storage']
        body += (f"\n原临时存储配额为 {details['original_gib']} GiB，"
                 f"开机前已用 {details['used_bytes'] / GIB:.2f} GiB。"
                 f"本次开机申请 {details['requested_gib']} GiB，"
                 f"平台返回 {details.get('actual_gib', '未知')} GiB。")
        if not details.get('check_ok'):
            subject = '【GPUShare】已开机，存储读数需要核对，授权已失效'
            body += '\n未能确认配额和已用空间符合预期，请在控制台核对。不会自动调整或重试开机。'
    if event == 'external_start':
        when = timestamp(state['external_started_at']).astimezone(ZoneInfo('Asia/Shanghai'))
        subject = '【GPUShare】实例已通过其他途径开机，本次授权已失效'
        body = (f"已确认 {state['gpu_model']} × {state['gpu_count']} 实例运行。\n"
                f"实例 ID 为 {state['instance_id']}，机器 ID 为 {state['machine_id']}。\n"
                f"平台记录的开机时间为北京时间 {when:%Y-%m-%d %H:%M:%S}。\n"
                f"此次开机由本任务以外的操作触发。本轮自动开机请求共 {state.get('start_attempts_used', 0)} 次。\n"
                "本次授权已失效，以后关机不会触发本次任务再次开机。")
    send_mail(subject, body)
    state['last_notice'] = key
    state['last_notice_epoch'] = now


def credential_version(path):
    try:
        st = Path(path).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def wait_for_next_check(delay, env_path, version, watch_credential=False):
    """Notice an atomic local token replacement even during authentication backoff."""
    if not watch_credential:
        time.sleep(delay)
        return
    end = time.monotonic() + delay
    while True:
        if credential_version(env_path) != version:
            return
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(2, remaining))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--grant', default='state/one-time-start-authorization.json')
    parser.add_argument('--config', default='config.json')
    parser.add_argument('--monitor-state', default='state/state.json')
    parser.add_argument('--env-file', default='.env')
    parser.add_argument('--dry-run', action='store_true', help='Read-only; never save or dispatch a start')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    with process_lock(args.grant):
        while True:
            started = time.monotonic()
            env_version = credential_version(args.env_file)
            state = load_state(args.grant)
            if not state:
                raise SafetyError('authorization_file_missing')
            if not state.get('automatic_executor_enabled') and state.get('phase') not in COMPLETED:
                LOG.info('INACTIVE: no active authorization')
                return 0
            try:
                refresh_environment(args.env_file)
                cfg = selected_config(load_state(args.config), state)
                def persist(value):
                    save_state(args.grant, value)
                def before_dispatch():
                    latest = load_state(args.grant)
                    if (latest != state
                            or latest.get('authorization_consumed')
                            or not latest.get('automatic_executor_enabled')
                            or load_state(args.monitor_state).get('paused')):
                        raise SafetyError('authorization_or_monitor_state_changed')
                    selected_config(load_state(args.config), latest)
                state, event = step(state, cfg, CloudAPI(cfg), persist, clock=utcnow,
                                    paused=load_state(args.monitor_state).get('paused', False),
                                    allow_write=not args.dry_run, before_dispatch=before_dispatch)
                state['read_errors'] = 0
            except AuthenticationError:
                state = load_state(args.grant)
                state['phase'] = event = 'waiting_auth'
                state['read_errors'] = state.get('read_errors', 0) + 1
            except SafetyError as error:
                state = load_state(args.grant)
                state['phase'] = event = 'blocked_safety'
                state['safety_reason'] = str(error)
                state['read_errors'] = state.get('read_errors', 0) + 1
            except (ProbeError, OSError, ValueError, KeyError):
                state = load_state(args.grant)
                state['phase'] = event = 'read_failure'
                state['read_errors'] = state.get('read_errors', 0) + 1
            if args.dry_run:
                LOG.info('DRY_RUN: %s; no start request sent', event)
                return 0
            # Consumption and pending reservations must survive notification failures.
            save_state(args.grant, state)
            try:
                notify(state, event, time.time())
            except Exception as error:
                LOG.error('Notification failed: %s', type(error).__name__)
            save_state(args.grant, state)
            LOG.info('%s instance=%s upper_bound=%s', event, state['instance_id'],
                     state.get('last_hourly_upper_bound_cny', 'unknown'))
            if state.get('authorization_consumed'):
                if state.get('last_notice') == event and event in COMPLETED:
                    return 0
                time.sleep(60)
                continue
            if not state.get('automatic_executor_enabled'):
                return 0
            delay = 30 + random.uniform(0, 10)
            if state.get('read_errors'):
                delay = min(900, 60 * 2 ** min(state['read_errors'] - 1, 4))
            wait_for_next_check(max(1, delay - (time.monotonic() - started)),
                                args.env_file, env_version,
                                watch_credential=event == 'waiting_auth')


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        LOG.error('Worker stopped: %s', type(error).__name__)
        raise SystemExit(1)

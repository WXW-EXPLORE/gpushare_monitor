"""Local instance registry. Only the verified active subset is exposed to inventory scans."""
import hashlib
import json
import re
import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import one_time_start as worker
from gpushare_monitor import ProbeError, validate


class InvalidBinding(ValueError):
    pass


KEYS = ('instance_id', 'machine_id', 'gpu_model', 'gpu_count')


def binding(row):
    return {key: row[key] for key in KEYS}


def revision(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()


def rows(cfg):
    active = [] if cfg.get('queue_empty') else [cfg['target'], *cfg.get('additional_targets', [])]
    return [dict(t, queued=True) for t in active] + [
        dict(t, queued=False) for t in cfg.get('saved_instances', [])]


def find(cfg, instance):
    return next((r for r in rows(cfg) if r.get('instance_id') == instance), None)


def build(cfg, items):
    """One atomic document for both lists, including a truly empty monitor queue."""
    result = {k: v for k, v in cfg.items()
              if k not in ('target', 'additional_targets', 'saved_instances', 'queue_empty')}
    result['queue_revision'] = secrets.token_hex(12)
    active, saved, seen = [], [], set()
    for item in items:
        row = item.copy()
        if not row.get('instance_id') or row['instance_id'] in seen:
            raise InvalidBinding('实例 ID 必须唯一。')
        seen.add(row['instance_id'])
        if row.pop('queued'):
            if row.get('issue'):
                raise InvalidBinding('请先修正绑定并保存。')
            active.append(row)
        else:
            saved.append(row)
    result['saved_instances'] = saved
    if active:
        result['target'] = active[0]
        if active[1:]:
            result['additional_targets'] = active[1:]
        if cfg['target']['gpu_model'] != active[0]['gpu_model']:
            parts = urlsplit(cfg['source']['url'])
            query = dict(parse_qsl(parts.query, keep_blank_values=True))
            query.update(gpuName=active[0]['gpu_model'], pn='1')
            result['source'] = dict(cfg['source'], url=urlunsplit(parts._replace(query=urlencode(query))))
    else:
        # Retain the API template and IMAP listener, never poll a fallback market.
        result['queue_empty'] = True
        result['target'] = dict(match_mode='gpu_model', gpu_model=cfg['target']['gpu_model'],
                                gpu_count=1, console_url=cfg['target'].get('console_url', 'https://gpushare.com/'))
    validate(result)
    return result


def replace(cfg, previous, edited):
    items = rows(cfg)
    if not previous:
        items.append(edited)
    else:
        index = next((i for i, row in enumerate(items) if row['instance_id'] == previous), None)
        if index is None:
            raise InvalidBinding('记录已变更，请刷新。')
        if edited is None:
            items.pop(index)
        else:
            items[index] = edited
    return build(cfg, items)


def gpu_label(row):
    model = row.get('gpu_model') or ''
    match = re.fullmatch(r'(.+?)[- ](\d+(?:\.\d+)?)\s*G(?:B)?', model, re.I)
    memory = row.get('gpu_memory') or (match[2] + ' GB' if match else '显存未知')
    return f'{match[1] if match else model} · {memory}' if model else '型号待核验'


def verify(cfg, instance, machine):
    """Resolve the GPU and quantity from the exact account-owned instance, never browser fields."""
    validate(cfg)
    try:
        record = worker.CloudAPI(cfg).instance(instance)
    except worker.SafetyError as exc:
        if str(exc) == 'exact_instance_missing_or_duplicated':
            raise InvalidBinding('当前账户未查到唯一匹配的实例，请核对实例 ID。') from None
        raise
    if record.get('instanceId') != instance or record.get('deleted') != 0:
        raise InvalidBinding('实例不存在或已删除。')
    actual = record.get('machineId', '')
    if not isinstance(actual, str) or not re.fullmatch(r'MACH[A-Za-z0-9]+', actual):
        raise InvalidBinding('平台未返回有效机器 ID。')
    if machine and machine != actual:
        raise InvalidBinding('机器 ID 与该实例不匹配。可留空机器 ID，让系统重新识别。')
    host = record.get('machine')
    model = host.get('gpuName') if isinstance(host, dict) else None
    units = record.get('unit')
    if (not isinstance(model, str) or not model.strip() or len(model) > 96
            or not isinstance(host, dict) or host.get('vmType') != 'docker'
            or type(units) is not int or units < 1):
        raise InvalidBinding('无法核验实例的 GPU 型号、卡数或运行类型。')
    row = dict(match_mode='machine', instance_id=instance, machine_id=actual,
               gpu_model=model, gpu_count=units, checked_at=worker.utcnow().isoformat(timespec='seconds'),
               console_url=cfg['target'].get('console_url','https://gpushare.com/'))
    mem = re.fullmatch(r'(\d+(?:\.\d+)?)\s*G(?:B)?', str(host.get('gpuMemory','')), re.I)
    if mem:
        row['gpu_memory'] = mem[1] + ' GB'
    return row


def edit(cfg, data):
    """Return the new document and a safe feedback message. A bad edit never replaces a good row."""
    previous = data.get('previous', '')
    old = find(cfg, previous) if previous else None
    if previous and old is None:
        raise InvalidBinding('记录已变更，请刷新后重试。')
    if data['action'] == 'delete':
        if not old:
            raise InvalidBinding('请选择要删除的记录。')
        return replace(cfg, previous, None), '已删除本地记录，云端实例未变动。'
    instance, machine = data['instance'].strip(), data['machine'].strip()
    if not re.fullmatch(r'I[A-Za-z0-9]{1,95}', instance):
        raise InvalidBinding('实例 ID 应以大写 I 开头，后接英文字母或数字。')
    if machine and not re.fullmatch(r'MACH[A-Za-z0-9]{1,92}', machine):
        raise InvalidBinding('机器 ID 应以 MACH 开头，也可以留空自动识别。')
    if instance != previous and find(cfg, instance):
        raise InvalidBinding('此实例已存在，请编辑原记录。')
    if len(data['alias']) > 32 or data['queued'] not in ('0','1'):
        raise InvalidBinding('请核对备注和分区。')
    queued = data['queued'] == '1'
    same = old and previous == instance and old.get('machine_id') == machine
    try:
        row = verify(cfg, instance, machine)
    except ProbeError:
        if not (same and not queued and old['queued']):
            raise
        # An outage must not prevent stopping checks on an existing instance.
        row = dict(old, queued=False, alias=data['alias'].strip(),
                   issue='暂时无法连接或认证，请更新 Token 后重新核验。')
        return replace(cfg, previous, row), '已移出检测队列，暂未通过核验。'
    except InvalidBinding as exc:
        if old and not same and not old.get('issue'):
            raise
        row = dict(old if same else {}, instance_id=instance, machine_id=machine, issue=str(exc))
        queued = False
    row.update(queued=queued, alias=data['alias'].strip())
    msg = ('绑定未通过，已放入未监控分区。' + row['issue'] if row.get('issue') else
           '核验通过，已加入检测队列。' if queued else '核验通过，已保存至未监控分区。')
    return replace(cfg, previous, row), msg

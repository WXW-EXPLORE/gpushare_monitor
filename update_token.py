#!/usr/bin/env python3
"""Interactively validate and replace the local GPUShare read-only credential."""
from __future__ import annotations

import getpass
from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.error import HTTPError, URLError
import warnings

from gpushare_monitor import (
    AuthenticationError, BindingError, ProbeError, fetch_json, inventory_instance, target_configs, validate,
)

KEY = 'GPUSHARE_READ_AUTHORIZATION'
ROOT = Path(__file__).resolve().parent


class TokenFormatError(ValueError):
    """Invalid clipboard input. Never include the input in the error."""


class UpdateConfigError(ValueError):
    """Local configuration cannot be used to verify a replacement."""


class SaveError(OSError):
    """The atomic replacement of the local file failed."""


class InstanceAuthError(AuthenticationError):
    """The market accepted the value but the configured instance query did not."""


class InstanceReadError(ProbeError):
    """The bound instance could not be verified."""


def unquote(value):
    if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
        return value[1:-1].strip()
    return value


def normalize_token(value):
    """Accept a single browser header or its value without decoding the credential."""
    if not isinstance(value, str) or '\r' in value or '\n' in value:
        raise TokenFormatError('请输入单行的 Authorization 值')
    value = value.strip().removeprefix('\ufeff').strip()
    header = re.compile(r'''^(?:Authorization|"Authorization"|'Authorization')\s*[:：]\s*''',
                        re.IGNORECASE)
    if not header.match(value):
        value = unquote(value)
    if header.match(value):
        value = header.sub('', value, count=1)
        if value.endswith(('",', "',")):
            value = value[:-1]
    value = unquote(value)
    value = unquote(re.sub(r'^Bearer\s+', '', value, count=1, flags=re.IGNORECASE))
    # Keep punctuation inside opaque values. Only allow characters that remain
    # literal in double-quoted .env entries for systemd, shlex and the shell.
    if (not re.fullmatch(r'[A-Za-z0-9._~+/@%:|=\-]+', value)
            or value.lower() in {'bearer', 'authorization', 'null', 'undefined'}):
        raise TokenFormatError('请输入单行的 Authorization 值')
    return 'Bearer ' + value


def replace_authorization(text, authorization):
    authorization = normalize_token(authorization)
    entry = f'{KEY}="{authorization}"\n'
    pattern = re.compile(r'^\s*(?:export\s+)?' + KEY + r'\s*=')
    lines, replaced = [], False
    for line in text.splitlines(keepends=True):
        if pattern.match(line):
            if not replaced:
                lines.append(entry)
                replaced = True
        else:
            lines.append(line)
    if not replaced:
        if lines and not lines[-1].endswith(('\n', '\r')):
            lines.append('\n')
        lines.append(entry)
    return ''.join(lines)


def write_env(path, authorization):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('请使用项目目录内的普通 .env 文件')
    text = replace_authorization(path.read_text(encoding='utf-8'), authorization)
    fd, temporary = tempfile.mkstemp(prefix='.env-update-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def update(env_path, config_path, authorization):
    """Validate first; rejected credentials leave the local file untouched."""
    authorization = normalize_token(authorization)
    try:
        cfg = json.loads(Path(config_path).read_text(encoding='utf-8'))
        validate(cfg)
        headers = cfg['source'].get('headers', {})
        refs = [v for k, v in headers.items() if k.lower() == 'authorization']
        if refs != ['env:' + KEY]:
            raise ValueError()
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        raise UpdateConfigError() from exc
    previous = os.environ.get(KEY)
    try:
        os.environ[KEY] = authorization
        items = target_configs(cfg)
        markets = set()
        checked, stale = 0, 0
        for item in items or [cfg]:
            url = item['source']['url']
            if url not in markets:
                fetch_json(item['source'])
                markets.add(url)
            try:
                if not items:
                    # Even with no active instances require an authenticated read.
                    from one_time_start import CloudAPI
                    body = CloudAPI(item).read('/app/api/instance/list', {'pn': 1, 'ps': 1})
                    if not isinstance(body.get('list'), list):
                        raise InstanceReadError()
                elif item['target'].get('instance_id'):
                    inventory_instance(item, datetime.now(timezone.utc).isoformat())
                    checked += 1
            except AuthenticationError as exc:
                raise InstanceAuthError() from exc.__cause__
            except BindingError:
                stale += 1
            except ProbeError as exc:
                raise InstanceReadError() from exc.__cause__
        if stale and not checked:
            raise InstanceReadError()
    finally:
        if previous is None:
            os.environ.pop(KEY, None)
        else:
            os.environ[KEY] = previous
    try:
        write_env(env_path, authorization)
    except (OSError, ValueError) as exc:
        raise SaveError() from exc


def probe_message(error):
    """Only return local text and numeric HTTP statuses, never response bodies."""
    cause = error.__cause__
    if isinstance(error, AuthenticationError):
        status = f'（HTTP {cause.code}）' if isinstance(cause, HTTPError) else ''
        if isinstance(error, InstanceAuthError):
            return f'市场查询通过，但实例接口拒绝认证{status}。此凭据无法同时验证两项查询。'
        return f'平台拒绝认证{status}。请从浏览器中最新成功的市场请求复制 Authorization。'
    if isinstance(error, InstanceReadError):
        return '市场查询通过，但无法核实绑定实例。请检查实例状态、配置和网络。'
    if isinstance(cause, HTTPError):
        if cause.code == 429:
            return '平台限制了请求频率，请稍后重试。'
        return f'只读接口返回 HTTP {cause.code}，请稍后重试。'
    if isinstance(cause, (TimeoutError, URLError, OSError)) or isinstance(error, (OSError, HTTPException)):
        return '只读查询超时或网络连接失败，请稍后重试。'
    return '只读接口返回的数据无效或分页不完整，请稍后重试。'


def main():
    if not sys.stdin.isatty():
        print('请直接在服务器终端运行本命令，然后在隐藏提示中粘贴 Token。', file=sys.stderr)
        return 2
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            value = normalize_token(getpass.getpass('粘贴单行 Authorization 或 Token（输入隐藏），然后回车：'))
        print('输入格式已通过，正在只读验证市场和已绑定的实例…')
        update(ROOT / '.env', ROOT / 'config.json', value)
    except TokenFormatError:
        print('输入格式不符合要求。请只复制单行 Authorization 值，勿粘贴整组请求头。旧配置未修改。', file=sys.stderr)
        return 1
    except UpdateConfigError:
        print('请检查 config.json 及 Authorization 的 env:GPUSHARE_READ_AUTHORIZATION 引用。旧配置未修改。', file=sys.stderr)
        return 1
    except SaveError:
        print('只读验证成功，但 .env 保存失败。请检查文件和目录权限、剩余空间。旧配置未修改。', file=sys.stderr)
        return 1
    except getpass.GetPassWarning:
        print('终端无法隐藏输入，请在交互终端重试。旧配置未修改。', file=sys.stderr)
        return 1
    except (ProbeError, ValueError, OSError, HTTPException) as error:
        print(probe_message(error) + '旧配置未修改。', file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print('\n已取消。', file=sys.stderr)
        return 1
    command = ['systemctl', 'restart', 'gpushare-monitor.service']
    if os.geteuid() != 0:
        command.insert(0, 'sudo')
    try:
        subprocess.run(command, check=True)
    except (subprocess.CalledProcessError, OSError):
        print('Token 验证并保存成功（权限 600）；请手动运行 sudo systemctl restart gpushare-monitor.service', file=sys.stderr)
        return 1
    print('Token 验证成功，已替换旧值（权限 600）并重启 GPUShare 监控。')
    return 0


if __name__ == '__main__':
    sys.exit(main())

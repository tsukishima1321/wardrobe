"""Inspect the existing CLI configuration and control only its sync process."""
import json
import os
import tempfile
import time
from pathlib import Path

import requests
from django.conf import settings
from django.core.cache import cache
from filelock import FileLock, Timeout

from . import unit
from .unit import CloudError
from .records import task_records

CONFIG = 'aliyunpan_config.json'


def root():
    return settings.ALIYUNPAN_CONFIG_DIR


def read_json(path):
    try:
        data = json.loads(path.read_bytes())
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    raise CloudError(f'无法读取 {path.name}，请检查配置文件和权限。')


def write_json(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(json.dumps(data, ensure_ascii=False).encode())
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def tasks():
    items = read_json(root() / 'sync_drive/sync_drive_config.json').get('syncTaskList')
    if not isinstance(items, list) or not all(isinstance(t, dict) for t in items):
        raise CloudError('云盘任务配置格式错误。')
    return items


def active(config):
    return next((u for u in config.get('userList') or []
                 if u.get('userId') and u['userId'] == config.get('activeUID')), {})


def probe(user):
    token = (user.get('openapiToken') or {}).get('accessToken')
    if not token:
        return 'missing'
    try:
        response = requests.post(
            'https://openapi.alipan.com/adrive/v1.0/user/getDriveInfo',
            headers={'Authorization': 'Bearer ' + token}, json={},
            timeout=(3, 5), allow_redirects=False)
        if response.status_code == 401:
            return 'invalid'
        data = response.json()
        if response.status_code == 200 and data.get('user_id'):
            return 'valid' if data['user_id'] == user['userId'] else 'mismatch'
        if data.get('code') in ('AccessTokenInvalid', 'AccessTokenExpired', 'InvalidAccessToken'):
            return 'invalid'
        if response.status_code == 403:
            return 'denied'
    except (requests.RequestException, ValueError, AttributeError):
        pass
    return 'unknown'


def account(user, refresh):
    # A valid access token can be revoked before its local expiry time.
    token = (user.get('openapiToken') or {}).get('accessToken')
    key = f'aliyunpan:{hash((user.get("userId"), token))}'
    result = None if refresh else cache.get(key)
    if not result:
        result = dict(state=probe(user), checkedAt=int(time.time()))
        cache.set(key, result, 60 if result['state'] == 'valid' else 15)
    return dict(result, nickname=user.get('nickname', ''))


def status(refresh=False):
    problems = []
    try:
        user = active(read_json(root() / CONFIG))
        identity = account(user, refresh)
    except (CloudError, AttributeError, TypeError):
        user = {}
        identity = dict(state='unknown', nickname='', checkedAt=int(time.time()))
        problems.append('无法读取云盘账号配置。')
    try:
        configured = tasks()
    except CloudError as exc:
        configured = []
        problems.append(str(exc))
    items = []
    for task in configured:
        local = task.get('localFolderPath', '')
        items.append(dict(
            name=task.get('name') or Path(local).name, 
            # local=local,
            remote=task.get('panFolderPath'), drive=task.get('driveName'),
            mode=task.get('mode'), policy=task.get('policy'),
            accessible=bool(local) and Path(local).is_dir() and os.access(local, os.R_OK | os.X_OK),
            matches=not task.get('userId') or task['userId'] == user.get('userId'),
            records=task_records(root() / 'sync_drive', task.get('id', '')),
        ))
    return dict(account=identity, tasks=items, service=unit.status(), issue=' '.join(problems))


def warning(snapshot):
    """One combined warning, an empty string on recovery, or None if inconclusive."""
    reasons = []
    account_state = snapshot['account']['state']
    service_state = snapshot['service']['state']
    if account_state in ('invalid', 'missing', 'mismatch'):
        reasons.append('账号登录失效，请重新登录')
    elif account_state == 'denied':
        reasons.append('账号访问受限')
    if service_state in ('stopped', 'failed', 'missing'):
        reasons.append('备份服务已停止')
    elif service_state == 'restarting':
        reasons.append('备份进程已退出，正在自动重启')
    uploads = [t['records'] for t in snapshot['tasks'] if t['mode'] == 'upload']
    failed = sum(item['failed'] for item in uploads if item)
    if failed:
        reasons.append(f'{failed} 个文件上传失败')
    if reasons:
        return '云盘备份异常，' + '，'.join(reasons) + '。'
    if (account_state == 'valid' and service_state == 'running' and uploads
            and all(uploads) and not snapshot['issue']):
        return ''
    return None


def control(action, new_user=None):
    try:
        with FileLock(root() / '.wardrobe-sync.lock', timeout=0):
            if action == 'stop':
                return unit.control('stop')
            if action not in ('start', 'restart'):
                raise CloudError('未知的备份服务操作。')
            return _start(action, new_user)
    except Timeout:
        raise CloudError('备份服务正在切换，请稍后刷新。')
    except OSError:
        raise CloudError('无法更新备份配置，请检查目录权限。')


def _start(action, new_user):
    config = read_json(root() / CONFIG)
    user = new_user or active(config)
    uid = user.get('userId')
    items = tasks()
    if not items or any(t.get('mode') != 'upload' or t.get('policy') != 'increment' for t in items):
        raise CloudError('仅支持从管理页启动现有的增量上传任务。')
    if not uid or any(t.get('userId') not in ('', None, uid) for t in items) or (
            new_user and config.get('activeUID') not in ('', None, uid)):
        raise CloudError('授权账号与原备份账号不一致，未切换账号。')
    if not new_user:
        # Allow the CLI to refresh an expired access token at startup.
        return unit.control(action)
    if probe(user) != 'valid':
        raise CloudError('无法验证云盘账号，请检查网络或重新授权。')

    # Explicit stop also cancels a scheduled automatic restart.
    restore = unit.status()['state'] in ('running', 'starting', 'restarting')
    unit.control('stop')
    try:
        config = read_json(root() / CONFIG)
        if config.get('activeUID') not in ('', None, uid):
            raise CloudError('当前账号已更改，请刷新后重试。')
        previous = active(config)
        if previous:
            for field in ('nickname', 'ticketId', 'openapiToken', 'webapiToken'):
                previous[field] = user.get(field)
        else:
            config['userList'] = [*(config.get('userList') or []), user]
        config['activeUID'] = uid
        write_json(root() / CONFIG, config)
    except (CloudError, OSError):
        if restore:
            unit.control('start')
        raise
    try:
        return unit.control('start')
    except CloudError:
        raise CloudError('已更新账号，备份未能启动。请检查服务后点击“启动”。')

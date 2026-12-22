"""Control the single user unit owned by the Django service account."""
import os
import subprocess
import time

UNIT = 'wardrobe-aliyunpan.service'
ACTIONS = ('start', 'stop', 'restart')


class CloudError(Exception):
    pass


def _systemctl(command, *options):
    env = dict(os.environ, LC_ALL='C')
    env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
    try:
        return subprocess.run(
            ['/usr/bin/systemctl', '--user', '--no-pager', command, *options, UNIT],
            env=env, timeout=4 if command == 'show' else 25,
            check=True, text=True, capture_output=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise CloudError('无法操作云盘备份服务，请检查 systemd 用户服务。') from None


def status():
    try:
        output = _systemctl('show', '--property=LoadState,ActiveState,SubState,MainPID,'
                            'UnitFileState,ActiveEnterTimestampMonotonic')
    except CloudError:
        return dict(state='unavailable', enabled=None, since=None)
    props = dict(line.split('=', 1) for line in output.splitlines() if '=' in line)
    active = props.get('ActiveState')
    if props.get('LoadState') == 'not-found':
        state = 'missing'
    elif props.get('SubState') == 'auto-restart':
        state = 'restarting'
    elif active == 'active':
        state = 'running' if int(props.get('MainPID', 0)) else 'stopped'
    else:
        state = {'activating': 'starting', 'deactivating': 'stopping', 'failed': 'failed',
                 'inactive': 'stopped'}.get(active, 'unavailable')
    since = int(props.get('ActiveEnterTimestampMonotonic') or 0) / 1_000_000
    return dict(state=state, enabled=props.get('UnitFileState') == 'enabled',
                since=int(time.time() - time.monotonic() + since) if since and state == 'running' else None)


def control(action):
    if action not in ACTIONS:
        raise CloudError('未知的备份服务操作。')
    _systemctl(action)
    result = status()
    if action == 'stop' and result['state'] != 'stopped':
        raise CloudError('未能确认服务已停止，请刷新后检查。')
    if action != 'stop' and result['state'] != 'running':
        raise CloudError('服务未正常启动，请检查账号和任务配置。')
    return result

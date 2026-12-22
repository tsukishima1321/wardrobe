"""Bridge the CLI's browser authorization and Enter prompt across HTTP requests."""
import os
import re
import select
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from django.conf import settings
from filelock import FileLock

from .service import CONFIG, CloudError, active, read_json, control, root, write_json

PENDING = ('starting', 'waiting', 'confirming')
URL = re.compile(rb'https://openapi\.alipan\.com/oauth/authorize\?[^\s\x1b]+')


def _state():
    return root() / '.wardrobe-login.json'


def _lock():
    return FileLock(root() / '.wardrobe-login.lock', timeout=3)


def _current():
    if not _state().exists():
        return {}
    state = read_json(_state())
    if time.time() >= state['expiresAt'] and state['state'] in PENDING:
        state.update(state='error', message='授权已超时，请重新登录。')
        state.pop('url', None)
    return state


def login(owner, action=None, login_id=None):
    with _lock():
        state = _current()
        if action == 'start' and state.get('state') not in PENDING:
            read_json(root() / CONFIG)
            state = dict(id=uuid.uuid4().hex, owner=owner, state='starting',
                         expiresAt=int(time.time()) + 40)
            write_json(_state(), state)
            threading.Thread(target=_worker, args=(state['id'],), daemon=True).start()
        if not state or state['owner'] != owner:
            if action:
                raise CloudError('已有其他管理员在登录，或授权已失效。')
            return None
        if action in ('confirm', 'cancel'):
            if state['id'] != login_id or state['state'] not in ('starting', 'waiting'):
                raise CloudError('授权状态已改变，请刷新后重试。')
            if action == 'confirm':
                if state['state'] != 'waiting':
                    raise CloudError('请等待授权链接。')
                state.update(state='confirming', expiresAt=int(time.time()) + 100)
            else:
                state.update(state='cancelled')
            state.pop('url', None)
            write_json(_state(), state)
        return {k: v for k, v in state.items() if k != 'owner'}


def _update(login_id, **values):
    with _lock():
        state = _current()
        if state.get('id') != login_id or state['state'] not in PENDING:
            return False
        state.pop('url', None)
        state.update(values)
        write_json(_state(), state)
        return True


def _authorize(proc, login_id):
    output = b''
    while True:
        state = _current()
        if state.get('id') != login_id or state['state'] not in PENDING:
            return False
        if state['state'] == 'confirming':
            proc.communicate(input=b'\n', timeout=65)
            return True
        if proc.poll() is not None:
            raise CloudError('登录程序已退出，请检查网络或客户端配置。')
        if state['state'] == 'waiting':
            time.sleep(.3)
            continue
        if select.select([proc.stdout], [], [], .3)[0]:
            output += os.read(proc.stdout.fileno(), 8192)
            match = URL.search(output)
            if match and b'\n' in output[match.end():]:
                _update(login_id, state='waiting', url=match.group().decode(),
                        expiresAt=int(time.time()) + 300)


def _worker(login_id):
    try:
        # Never give the login subprocess a live config or a previous token.
        with tempfile.TemporaryDirectory(dir=root()) as directory:
            config = read_json(root() / CONFIG)
            config.update(activeUID='', userList=[])
            path = Path(directory) / CONFIG
            write_json(path, config)
            env = dict(os.environ, ALIYUNPAN_CONFIG_DIR=directory, ALIYUNPAN_VERBOSE='0')
            with subprocess.Popen([settings.ALIYUNPAN_BIN, 'login'], env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT) as proc:
                try:
                    if not _authorize(proc, login_id):
                        return
                finally:
                    if proc.poll() is None:
                        proc.kill()
            user = active(read_json(path))
            # aliyunpan can exit 0 after a failed login.
            if proc.returncode or not user.get('ticketId'):
                raise CloudError('授权未完成，请重新打开授权页并完成扫码。')
            if not _update(login_id, state='confirming', expiresAt=int(time.time()) + 45):
                return
            control('restart', user)
            _update(login_id, state='success')
    except CloudError as exc:
        _update(login_id, state='error', message=str(exc))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        _update(login_id, state='error', message='云盘登录失败，请检查客户端和网络后重试。')

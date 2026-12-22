import json
import struct
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import requests
from django.test import SimpleTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from .aliyunpan import login, records, service, unit
from .views.aliyunpan_views import cloud_backup


class CloudBackupTests(SimpleTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(self.settings(ALIYUNPAN_CONFIG_DIR=self.root))
        self.user = dict(userId='original', ticketId='private', openapiToken={'accessToken': 'secret'})
        self.config = self.root / service.CONFIG
        service.write_json(self.config, dict(activeUID='original', userList=[self.user], cacheSize=32))
        drive = self.root / 'sync_drive'
        drive.mkdir()
        service.write_json(drive / 'sync_drive_config.json', dict(syncTaskList=[
            dict(id='task', name='图片备份', localFolderPath=str(self.root), panFolderPath='/imagebed',
                 userId='original', policy='increment', mode='upload')]))

    def test_status_requires_staff_and_does_not_expose_credentials(self):
        factory = APIRequestFactory()
        for role, expected in [(None, 401), (False, 403), (True, 200)]:
            req = factory.get('/backup/aliyunpan/?refresh=1')
            if role is not None:
                force_authenticate(req, SimpleNamespace(is_staff=role, is_authenticated=True))
            with patch.object(unit, 'status', return_value={'state': 'running'}), patch.object(service, 'probe', return_value='valid'):
                res = cloud_backup(req)
            self.assertEqual(res.status_code, expected)
        self.assertNotIn(b'private', res.content)
        self.assertNotIn(b'secret', res.content)
        self.assertIn('no-store', res['Cache-Control'])
        self.assertIsNone(json.loads(res.content)['tasks'][0]['records'])

    @patch.object(service.requests, 'post')
    def test_probe_distinguishes_network_errors_and_invalid_tokens(self, post):
        post.side_effect = requests.Timeout()
        self.assertEqual(service.probe(self.user), 'unknown')
        post.side_effect = None
        post.return_value.status_code = 401
        self.assertEqual(service.probe(self.user), 'invalid')
        post.return_value.status_code = 200
        post.return_value.json.return_value = {'user_id': 'other'}
        self.assertEqual(service.probe(self.user), 'mismatch')

    def test_warnings_are_combined_and_unknown_is_not_recovery(self):
        snapshot = dict(account=dict(state='invalid'), service=dict(state='stopped'), issue='',
                        tasks=[dict(mode='upload', records=dict(failed=n)) for n in (1, 2)])
        warning = service.warning(snapshot)
        for reason in ('登录失效', '服务已停止', '3 个文件上传失败'):
            self.assertIn(reason, warning)
        snapshot['service']['state'] = 'running'
        snapshot['tasks'] = [dict(mode='upload', records=dict(failed=0))]
        snapshot['account']['state'] = 'unknown'
        self.assertIsNone(service.warning(snapshot))
        snapshot['account']['state'] = 'valid'
        self.assertEqual(service.warning(snapshot), '')
        snapshot['tasks'][0]['records'] = None
        self.assertIsNone(service.warning(snapshot))

    @patch.object(unit, 'control')
    def test_only_staff_can_control_the_fixed_service(self, control):
        control.return_value = {'state': 'stopped'}
        for staff, action, expected in [(False, 'service-stop', 403), (True, 'service-disable', 400),
                                        (True, 'service-stop', 200)]:
            req = APIRequestFactory().post('/', {'action': action, 'unit': 'other'}, format='json')
            force_authenticate(req, SimpleNamespace(is_staff=staff, is_authenticated=True))
            self.assertEqual(cloud_backup(req).status_code, expected)
        control.assert_called_once_with('stop')

    @patch.object(unit, '_systemctl')
    def test_auto_restart_and_explicit_stop(self, command):
        command.return_value = 'ActiveState=activating\nSubState=auto-restart\nUnitFileState=enabled'
        self.assertEqual(unit.status(), dict(state='restarting', since=None, enabled=True))
        command.return_value = 'ActiveState=inactive\nSubState=dead'
        self.assertEqual(unit.control('stop')['state'], 'stopped')
        self.assertRaises(service.CloudError, unit.control, 'restart')
        self.assertRaises(service.CloudError, unit.control, 'disable')

    def test_login_is_scoped_to_owner_and_attempt(self):
        with patch.object(login.threading, 'Thread'):
            first = login.login(1, 'start')
            self.assertIsNone(login.login(2))
            self.assertRaises(service.CloudError, login.login, 2, 'cancel', first['id'])
            login.login(1, 'cancel', first['id'])
            second = login.login(1, 'start')
            self.assertFalse(login._update(first['id'], state='success'))
            self.assertEqual(login.login(1)['id'], second['id'])

    @patch.object(unit, 'control')
    @patch.object(unit, 'status', return_value={'state': 'running'})
    @patch.object(service, 'probe', return_value='valid')
    def test_account_check_precedes_process_stop(self, probe, status, control):
        self.assertRaises(service.CloudError, service.control, 'restart', dict(self.user, userId='wrong'))
        control.assert_not_called()
        self.assertEqual(service.active(service.read_json(self.config)), self.user)
        service.control('restart', dict(self.user, ticketId='replacement'))
        self.assertEqual(control.call_args_list, [call('stop'), call('start')])
        config = service.read_json(self.config)
        self.assertEqual(service.active(config)['ticketId'], 'replacement')
        self.assertEqual(config['cacheSize'], 32)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)

    def test_committed_bolt_root_and_upload_counts(self):
        # Minimal v2 pages: older transaction points to an unused page.
        data = bytearray(4096 * 5)
        for page, root, tx in [(0, 4, 2), (1, 2, 3)]:
            struct.pack_into('<IIIIQQQQQQ', data, page * 4096 + 16,
                             0xED0CDAED, 2, 4096, 0, root, 0, 0, 5, tx, 0)

        def leaf(page, flags, key, value):
            offset = page * 4096
            struct.pack_into('<QHHIIIII', data, offset, page, 2, 1, 0, flags, 16, len(key), len(value))
            data[offset + 32:offset + 32 + len(key) + len(value)] = key + value

        leaf(2, 1, b'/', struct.pack('<QQ', 3, 0))
        stamp = '2026-12-22 12:30:05'
        leaf(3, 0, b'key', json.dumps(dict(action='upload', status='success', statusUpdateTime=stamp)).encode())
        folder = self.root / 'task'
        folder.mkdir()
        (folder / 'sync.bolt').write_bytes(data)
        self.assertEqual(records.task_records(self.root, 'task')['lastSuccess'], stamp)
        states = ['create', 'uploading', 'illegal', 'failed']
        counts = records.summarize(dict(action='upload', status=s) for s in states)
        self.assertEqual((counts['pending'], counts['uploading'], counts['failed']), (1, 1, 2))

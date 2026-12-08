#!/usr/bin/python
# -*- coding: utf-8 -*-
# pyright: reportMissingImports=false
# pylint: disable=import-error
"""Functional tests exercising sysctl_file with a real AnsibleModule and real filesystem."""

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

from contextlib import contextmanager
import json
import os
import shutil
import stat
import tempfile
import unittest
from unittest.mock import patch

from ansible.module_utils import basic
from ansible.module_utils.common.text.converters import to_bytes
from ansible_collections.aursu.baseprofile.plugins.modules.sysctl_file import (
    HEADER,
    SysctlFileModule,
)


@contextmanager
def _module_args_context(args_payload):
    """Cross-version helper compatible with ansible-core 2.15 through 2.21+."""
    try:
        from ansible.module_utils.testing import patch_module_args
    except ImportError:
        encoded = to_bytes(json.dumps({'ANSIBLE_MODULE_ARGS': args_payload}))
        with patch.object(basic, '_ANSIBLE_ARGS', encoded):
            yield
        return
    with patch_module_args(args_payload):
        yield


class _ExitJson(Exception):
    def __init__(self, payload):
        super(_ExitJson, self).__init__(payload)
        self.payload = payload


class _FailJson(Exception):
    def __init__(self, payload):
        super(_FailJson, self).__init__(payload)
        self.payload = payload


class _RealAnsibleModuleHarness:
    """Builds a real AnsibleModule fed through Ansible's JSON argument protocol."""

    @staticmethod
    def _exit_json(*args, **kwargs):
        kwargs.setdefault('changed', False)
        raise _ExitJson(kwargs)

    @staticmethod
    def _fail_json(*args, **kwargs):
        kwargs['failed'] = True
        raise _FailJson(kwargs)

    def invoke(self, params, conf_dir, proc_dir, check_mode=False, diff_mode=True):
        args_payload = dict(params)
        args_payload['_ansible_check_mode'] = check_mode
        args_payload['_ansible_diff'] = diff_mode

        with _module_args_context(args_payload), \
             patch.object(basic.AnsibleModule, 'exit_json', side_effect=self._exit_json), \
             patch.object(basic.AnsibleModule, 'fail_json', side_effect=self._fail_json), \
             patch.object(basic.AnsibleModule, 'set_fs_attributes_if_different', side_effect=lambda file_args, changed: changed):
            try:
                module = basic.AnsibleModule(
                    argument_spec=SysctlFileModule.ARGUMENT_SPEC,
                    required_if=SysctlFileModule.REQUIRED_IF,
                    supports_check_mode=True,
                )
                SysctlFileModule(module, conf_dir=conf_dir, proc_dir=proc_dir).run()
            except _ExitJson as exc:
                return False, exc.payload
            except _FailJson as exc:
                return True, exc.payload
        raise AssertionError('module neither exited nor failed')


class TestSysctlFileFunctional(unittest.TestCase):
    """Multi-step end-to-end workflows against real files and a real AnsibleModule."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='baseprofile-sysctl-func-')
        self.conf_dir = os.path.join(self.root, 'sysctl.d')
        self.proc_dir = os.path.join(self.root, 'proc_sys')
        os.makedirs(self.conf_dir)
        self.harness = _RealAnsibleModuleHarness()
        self._seed_proc({
            'fs.inotify.max_user_instances': '128\n',
            'fs.inotify.max_user_watches': '65536\n',
            'net.ipv4.ip_local_port_range': '32768\t60999\n',
            'vm.swappiness': '60\n',
        })

    def tearDown(self):
        shutil.rmtree(self.root)

    def _seed_proc(self, mapping):
        for key, raw in mapping.items():
            path = os.path.join(self.proc_dir, *key.split('.'))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(raw)

    def _read_proc(self, key):
        path = os.path.join(self.proc_dir, *key.split('.'))
        with open(path, 'r', encoding='utf-8') as handle:
            return handle.read()

    def _read_conf(self, name):
        with open(os.path.join(self.conf_dir, name), 'r', encoding='utf-8') as handle:
            return handle.read()

    def test_full_lifecycle_create_idempotent_drift_comment_and_absent(self):
        params = {
            'name': '60-inotify-kind.conf',
            'reason': 'Allow kind nodes to watch enough files without hitting inotify limits.',
            'settings': {
                'fs.inotify.max_user_instances': 512,
                'net.ipv4.ip_local_port_range': '32768 60999',
            },
        }

        # 1. Check mode previews both file creation and single drifted parameter.
        failed, check_res = self.harness.invoke(params, self.conf_dir, self.proc_dir, check_mode=True)
        self.assertFalse(failed)
        self.assertTrue(check_res['changed'])
        self.assertTrue(check_res['file_changed'])
        self.assertEqual(check_res['changed_keys'], ['fs.inotify.max_user_instances'])
        self.assertEqual(len(check_res['diff']), 2)
        self.assertEqual(os.listdir(self.conf_dir), [])
        self.assertEqual(self._read_proc('fs.inotify.max_user_instances'), '128\n')

        # 2. Apply creates file with 0644 mode and writes only the drifted kernel value.
        failed, create_res = self.harness.invoke(params, self.conf_dir, self.proc_dir)
        self.assertFalse(failed)
        self.assertTrue(create_res['changed'] and create_res['file_changed'])
        self.assertEqual(create_res['changed_keys'], ['fs.inotify.max_user_instances'])
        conf_path = os.path.join(self.conf_dir, '60-inotify-kind.conf')
        self.assertEqual(stat.S_IMODE(os.stat(conf_path).st_mode), 0o644)
        self.assertEqual(self._read_proc('fs.inotify.max_user_instances'), '512')
        self.assertEqual(self._read_proc('net.ipv4.ip_local_port_range'), '32768\t60999\n')

        # 3. Second run is completely idempotent.
        failed, idem_res = self.harness.invoke(params, self.conf_dir, self.proc_dir)
        self.assertFalse(failed)
        self.assertFalse(idem_res['changed'])
        self.assertFalse(idem_res['file_changed'])
        self.assertEqual(idem_res['changed_keys'], [])

        # 4. Simulate manual kernel drift via sysctl -w: kernel fixed, file untouched.
        self._seed_proc({'fs.inotify.max_user_instances': '256\n'})
        failed, drift_res = self.harness.invoke(params, self.conf_dir, self.proc_dir)
        self.assertFalse(failed)
        self.assertTrue(drift_res['changed'])
        self.assertFalse(drift_res['file_changed'])
        self.assertEqual(drift_res['changed_keys'], ['fs.inotify.max_user_instances'])
        self.assertEqual(self._read_proc('fs.inotify.max_user_instances'), '512')

        # 5. Comment-only change rewrites file and touches nothing in /proc/sys.
        updated_params = dict(params, reason='Updated explanation for kind cluster nodes.')
        failed, comment_res = self.harness.invoke(updated_params, self.conf_dir, self.proc_dir)
        self.assertFalse(failed)
        self.assertTrue(comment_res['changed'] and comment_res['file_changed'])
        self.assertEqual(comment_res['changed_keys'], [])
        self.assertIn('Updated explanation', self._read_conf('60-inotify-kind.conf'))

        # 6. Local manual edit inside owned file is overwritten whole.
        with open(conf_path, 'a', encoding='utf-8') as handle:
            handle.write('vm.swappiness = 1\n')
        failed, overwrite_res = self.harness.invoke(updated_params, self.conf_dir, self.proc_dir)
        self.assertFalse(failed)
        self.assertTrue(overwrite_res['file_changed'])
        self.assertNotIn('vm.swappiness', self._read_conf('60-inotify-kind.conf'))
        self.assertTrue(self._read_conf('60-inotify-kind.conf').startswith(HEADER))

        # 7. state=absent removes the file and is idempotent on repeat.
        absent_params = {'name': '60-inotify-kind.conf', 'state': 'absent'}
        failed, rm_res = self.harness.invoke(absent_params, self.conf_dir, self.proc_dir)
        self.assertFalse(failed)
        self.assertTrue(rm_res['changed'] and rm_res['file_changed'])
        self.assertFalse(os.path.exists(conf_path))

        failed, rm_again = self.harness.invoke(absent_params, self.conf_dir, self.proc_dir)
        self.assertFalse(failed)
        self.assertFalse(rm_again['changed'])

    def test_required_if_enforced_by_real_ansible_module(self):
        failed, res = self.harness.invoke(
            {'name': '60-missing-settings.conf', 'state': 'present'},
            self.conf_dir,
            self.proc_dir,
        )
        self.assertTrue(failed)
        self.assertIn('settings', res['msg'])

    def test_unknown_key_leaves_filesystem_untouched(self):
        failed, res = self.harness.invoke(
            {
                'name': '60-bad.conf',
                'settings': {
                    'vm.swappiness': 10,
                    'kernel.nonexistent_param': 1,
                },
            },
            self.conf_dir,
            self.proc_dir,
        )
        self.assertTrue(failed)
        self.assertIn('nonexistent_param', res['msg'])
        self.assertEqual(os.listdir(self.conf_dir), [])
        self.assertEqual(self._read_proc('vm.swappiness'), '60\n')


if __name__ == '__main__':
    unittest.main()

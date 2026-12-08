#!/usr/bin/python
# -*- coding: utf-8 -*-
# pyright: reportMissingImports=false
# pylint: disable=import-error

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from ansible_collections.aursu.baseprofile.plugins.modules import sysctl_file
from ansible_collections.aursu.baseprofile.plugins.modules.sysctl_file import (
    HEADER,
    SysctlFile,
    SysctlFileModule,
    normalised,
)

REASON = (
    'kind clusters on this host: containerd in a kind node fails with "failed to create '
    'inotify fd: too many open files" at the kernel default of 128.'
)
SETTINGS = {'fs.inotify.max_user_instances': 512, 'fs.inotify.max_user_watches': 253727}


class TestSysctlFileModule(unittest.TestCase):
    """Module tests against a temporary sysctl.d and fake /proc/sys."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.conf = os.path.join(self.root, 'sysctl.d')
        self.proc = os.path.join(self.root, 'proc')
        os.makedirs(self.conf)
        self.kernel({'fs.inotify.max_user_instances': '128', 'fs.inotify.max_user_watches': '253727'})

    def tearDown(self):
        shutil.rmtree(self.root)

    def kernel(self, values):
        for key, value in values.items():
            path = os.path.join(self.proc, *key.split('.'))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(value + '\n')

    @staticmethod
    def read(path):
        with open(path, 'r', encoding='utf-8') as handle:
            return handle.read()

    def run_module(
        self,
        settings=None,
        check_mode=False,
        name='60-inotify-kind.conf',
        state='present',
        reason=REASON,
    ):
        module = MagicMock()
        module.params = {
            'name': name,
            'reason': reason,
            'state': state,
            'settings': SETTINGS if settings is None else settings,
        }
        module.check_mode = check_mode
        module.fail_json.side_effect = SystemExit
        module.atomic_move.side_effect = os.replace
        module.load_file_common_arguments.side_effect = lambda args: args
        module.set_fs_attributes_if_different.side_effect = lambda args, changed: changed
        try:
            SysctlFile(module, conf_dir=self.conf, proc_dir=self.proc).run()
        except SystemExit:
            pass
        return module

    @staticmethod
    def result(module):
        return module.exit_json.call_args.kwargs

    def test_backward_compatible_aliases(self):
        self.assertIs(SysctlFile, SysctlFileModule)
        self.assertEqual(normalised('32768\t60999\n'), '32768 60999')

    def test_renders_header_wrapped_reason_and_settings(self):
        self.run_module()
        lines = self.read(os.path.join(self.conf, '60-inotify-kind.conf')).splitlines()
        self.assertEqual(lines[0], HEADER)
        self.assertTrue(all(line.startswith('# ') and len(line) <= 78 for line in lines[1:-2]))
        self.assertEqual(lines[-2:], [
            'fs.inotify.max_user_instances = 512',
            'fs.inotify.max_user_watches = 253727',
        ])

    def test_writes_the_file_and_only_the_drifted_value(self):
        result = self.result(self.run_module())
        self.assertTrue(result['changed'] and result['file_changed'])
        self.assertEqual(result['changed_keys'], ['fs.inotify.max_user_instances'])
        self.assertEqual(self.read(os.path.join(self.proc, 'fs', 'inotify', 'max_user_instances')), '512')

    def test_second_run_changes_nothing(self):
        self.run_module()
        result = self.result(self.run_module())
        self.assertFalse(result['changed'])
        self.assertEqual(result['changed_keys'], [])

    def test_drift_alone_is_corrected_without_rewriting_the_file(self):
        self.run_module()
        self.kernel({'fs.inotify.max_user_instances': '128'})
        result = self.result(self.run_module())
        self.assertTrue(result['changed'])
        self.assertFalse(result['file_changed'])
        self.assertEqual(result['changed_keys'], ['fs.inotify.max_user_instances'])

    def test_reason_change_updates_file_without_touching_kernel(self):
        self.run_module(reason='initial reason')
        result = self.result(self.run_module(reason='updated reason'))
        self.assertTrue(result['changed'])
        self.assertTrue(result['file_changed'])
        self.assertEqual(result['changed_keys'], [])

    def test_check_mode_reports_and_writes_nothing(self):
        result = self.result(self.run_module(check_mode=True))
        self.assertTrue(result['file_changed'])
        self.assertEqual(result['changed_keys'], ['fs.inotify.max_user_instances'])
        self.assertFalse(os.path.exists(os.path.join(self.conf, '60-inotify-kind.conf')))
        self.assertEqual(self.read(os.path.join(self.proc, 'fs', 'inotify', 'max_user_instances')), '128\n')

    def test_tab_separated_running_value_matches_spaces(self):
        self.kernel({'net.ipv4.ip_local_port_range': '32768\t60999'})
        result = self.result(self.run_module({'net.ipv4.ip_local_port_range': '32768 60999'}))
        self.assertEqual(result['changed_keys'], [])

    def test_unknown_parameter_fails_before_writing(self):
        module = self.run_module({'fs.inotify.no_such_key': 1})
        self.assertIn('no_such_key', module.fail_json.call_args.kwargs['msg'])
        self.assertEqual(os.listdir(self.conf), [])

    def test_bad_names_and_values_are_refused(self):
        for settings, word in (
            ({'fs inotify': 1}, 'dotted'),
            ({'fs.inotify.max_user_instances': True}, 'integer'),
            ({'fs.inotify.max_user_instances': ''}, 'integer'),
            ({}, 'non-empty'),
        ):
            module = self.run_module(settings)
            self.assertIn(word, module.fail_json.call_args.kwargs['msg'])
        for bad_name in ('../evil.conf', '.hidden.conf', '60-x.conf\n'):
            module = self.run_module(name=bad_name)
            self.assertIn('plain file name', module.fail_json.call_args.kwargs['msg'])

    def test_clamped_value_fails_module(self):
        with patch(
            'ansible_collections.aursu.baseprofile.plugins.module_utils.sysctl_file.'
            'FileSystemProcSysClient.read',
            side_effect=['128', '253727', '1024'],
        ):
            module = self.run_module()
        self.assertIn('holds', module.fail_json.call_args.kwargs['msg'])
        module.exit_json.assert_not_called()

    def test_absent_removes_the_file_and_is_idempotent(self):
        self.run_module()
        first = self.result(self.run_module(state='absent', settings={}))
        self.assertTrue(first['changed'] and first['file_changed'])
        self.assertEqual(os.listdir(self.conf), [])

        second = self.result(self.run_module(state='absent', settings={}))
        self.assertFalse(second['changed'])
        self.assertFalse(second['file_changed'])

    def test_main_wires_ansible_module_and_runs(self):
        with patch('%s.AnsibleModule' % sysctl_file.__name__) as ansible_module, \
             patch.object(SysctlFileModule, 'run') as run_mock:
            sysctl_file.main()
        ansible_module.assert_called_once_with(
            argument_spec=SysctlFileModule.ARGUMENT_SPEC,
            required_if=SysctlFileModule.REQUIRED_IF,
            supports_check_mode=True,
        )
        run_mock.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()

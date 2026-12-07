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
from unittest.mock import MagicMock

from ansible_collections.aursu.baseprofile.plugins.modules.sysctl_file import HEADER, SysctlFile

REASON = ('kind clusters on this host: containerd in a kind node fails with "failed to create '
          'inotify fd: too many open files" at the kernel default of 128.')
SETTINGS = {'fs.inotify.max_user_instances': 512, 'fs.inotify.max_user_watches': 253727}


class TestSysctlFile(unittest.TestCase):
    """The module against a temporary sysctl.d and a fake /proc/sys."""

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
            with open(path, 'w') as handle:
                handle.write(value + '\n')

    def read(self, path):
        with open(path) as handle:
            return handle.read()

    def run_module(self, settings=None, check_mode=False, name='60-inotify-kind.conf', state='present'):
        module = MagicMock()
        module.params = {'name': name, 'reason': REASON, 'state': state,
                         'settings': SETTINGS if settings is None else settings}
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

    def result(self, module):
        return module.exit_json.call_args.kwargs

    def test_renders_header_wrapped_reason_and_settings(self):
        self.run_module()
        lines = self.read(os.path.join(self.conf, '60-inotify-kind.conf')).splitlines()
        self.assertEqual(lines[0], HEADER)
        self.assertTrue(all(line.startswith('# ') and len(line) <= 78 for line in lines[1:-2]))
        self.assertEqual(lines[-2:], ['fs.inotify.max_user_instances = 512',
                                      'fs.inotify.max_user_watches = 253727'])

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
        self.assertFalse(result['file_changed'])
        self.assertEqual(result['changed_keys'], ['fs.inotify.max_user_instances'])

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
        for settings, word in (({'fs inotify': 1}, 'dotted'), ({'fs.inotify.max_user_instances': True}, 'integer'),
                               ({'fs.inotify.max_user_instances': ''}, 'integer'), ({}, 'non-empty')):
            module = self.run_module(settings)
            self.assertIn(word, module.fail_json.call_args.kwargs['msg'])
        module = self.run_module(name='../evil.conf')
        self.assertIn('plain file name', module.fail_json.call_args.kwargs['msg'])

    def test_a_value_the_kernel_does_not_hold_fails(self):
        module = MagicMock()
        module.params = {'name': '60-x.conf', 'reason': '', 'state': 'present', 'settings': SETTINGS}
        module.fail_json.side_effect = SystemExit
        sysctl = SysctlFile(module, conf_dir=self.conf, proc_dir=self.proc)
        sysctl.running = MagicMock(return_value='1024')
        with self.assertRaises(SystemExit):
            sysctl.set_running('fs.inotify.max_user_instances', '512')
        self.assertIn('holds', module.fail_json.call_args.kwargs['msg'])

    def test_absent_removes_the_file(self):
        self.run_module()
        result = self.result(self.run_module(state='absent', settings={}))
        self.assertTrue(result['file_changed'])
        self.assertEqual(os.listdir(self.conf), [])


if __name__ == '__main__':
    unittest.main()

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

from ansible_collections.aursu.baseprofile.plugins.module_utils.base import C_LOCALE_ENV
from ansible_collections.aursu.baseprofile.plugins.modules import kernel_cleanup
from ansible_collections.aursu.baseprofile.plugins.modules.kernel_cleanup import (
    KernelCleanup,
    KernelCleanupModule,
    RetentionPolicy,
)

KERNELS_MOD = 'ansible_collections.aursu.general.plugins.module_utils.kernels'

DPKG_BEFORE = ''.join(
    'linux-image-%s-generic\tii \nlinux-modules-%s-generic\tii \n' % (v, v)
    for v in ('6.17.0-14', '6.17.0-20', '6.17.0-35', '7.0.0-43')
)
DPKG_AFTER = ''.join(
    'linux-image-%s-generic\tii \nlinux-modules-%s-generic\tii \n' % (v, v)
    for v in ('6.17.0-35', '7.0.0-43')
)
DPKG_AFTER_LATEST_ONLY = ''.join(
    'linux-image-%s-generic\tii \nlinux-modules-%s-generic\tii \n' % (v, v)
    for v in ('6.17.0-20', '7.0.0-43')
)


class TestKernelCleanupModule(unittest.TestCase):
    """End-to-end module tests through kernel_cleanup.main()."""

    def _run(self, outputs, check_mode=False, params=None, running_release='7.0.0-43-generic'):
        with patch('%s.AnsibleModule' % kernel_cleanup.__name__) as ansible_module, \
             patch('%s.os.uname' % KERNELS_MOD, return_value=('Linux', 'h', running_release, '', 'x86_64')):
            module = MagicMock()
            module.params = dict(
                {'latest_only': False, 'keep_last': 2, 'boot_dir': '/nonexistent-boot'},
                **(params or {}),
            )
            module.check_mode = check_mode
            module.get_bin_path.side_effect = lambda name, required=False: '/usr/bin/' + name
            module.run_command.side_effect = outputs
            module.fail_json.side_effect = SystemExit
            ansible_module.return_value = module
            try:
                kernel_cleanup.main()
            except SystemExit:
                pass
            return module

    @staticmethod
    def commands(module):
        return [call.args[0] for call in module.run_command.call_args_list]

    def test_backward_compatible_exports(self):
        self.assertIs(KernelCleanup, KernelCleanupModule)
        self.assertEqual(RetentionPolicy(True, 0).keep_count, 1)

    def test_main_sets_c_locale_environ(self):
        module = self._run([(0, DPKG_AFTER, '')])
        self.assertEqual(module.run_command_environ_update, C_LOCALE_ENV)

    def test_purges_the_old_kernels_and_verifies(self):
        module = self._run([(0, DPKG_BEFORE, ''), (0, '', ''), (0, DPKG_AFTER, '')])
        purge = self.commands(module)[1]
        self.assertEqual(purge[:3], ['/usr/bin/apt-get', '-y', 'purge'])
        self.assertEqual(sorted(purge[3:]), [
            'linux-image-6.17.0-14-generic', 'linux-image-6.17.0-20-generic',
            'linux-modules-6.17.0-14-generic', 'linux-modules-6.17.0-20-generic',
        ])
        result = module.exit_json.call_args.kwargs
        self.assertTrue(result['changed'])
        self.assertEqual(result['removed'], ['6.17.0-14', '6.17.0-20'])
        self.assertEqual(result['kept'], ['6.17.0-35', '7.0.0-43'])
        self.assertEqual(len(result['removed_packages']), 4)

    def test_reports_exact_boot_bytes_freed_from_real_boot_dir(self):
        boot_dir = tempfile.mkdtemp()
        try:
            for release, size in (('6.17.0-14-generic', 1024), ('6.17.0-20-generic', 2048)):
                with open(os.path.join(boot_dir, 'vmlinuz-%s' % release), 'wb') as handle:
                    handle.write(b'x' * size)
            module = self._run(
                [(0, DPKG_BEFORE, ''), (0, '', ''), (0, DPKG_AFTER, '')],
                params={'boot_dir': boot_dir},
            )
            self.assertEqual(module.exit_json.call_args.kwargs['boot_bytes_freed'], 3072)
        finally:
            shutil.rmtree(boot_dir)

    def test_latest_only_keeps_old_running_kernel(self):
        module = self._run(
            [(0, DPKG_BEFORE, ''), (0, '', ''), (0, DPKG_AFTER_LATEST_ONLY, '')],
            params={'latest_only': True, 'keep_last': 5},
            running_release='6.17.0-20-generic',
        )
        result = module.exit_json.call_args.kwargs
        self.assertTrue(result['changed'])
        self.assertEqual(result['kept'], ['6.17.0-20', '7.0.0-43'])
        self.assertEqual(result['removed'], ['6.17.0-14', '6.17.0-35'])

    def test_check_mode_reports_and_does_not_purge(self):
        module = self._run([(0, DPKG_BEFORE, '')], check_mode=True)
        self.assertEqual(len(self.commands(module)), 1)
        result = module.exit_json.call_args.kwargs
        self.assertTrue(result['changed'])
        self.assertEqual(result['removed'], ['6.17.0-14', '6.17.0-20'])

    def test_nothing_to_remove_reports_no_change(self):
        module = self._run([(0, DPKG_AFTER, '')])
        self.assertEqual(len(self.commands(module)), 1)
        self.assertFalse(module.exit_json.call_args.kwargs['changed'])

    def test_a_kernel_still_installed_after_purge_fails(self):
        module = self._run([(0, DPKG_BEFORE, ''), (0, '', ''), (0, DPKG_BEFORE, '')])
        self.assertIn('still installed', module.fail_json.call_args.kwargs['msg'])
        module.exit_json.assert_not_called()

    def test_a_failed_purge_fails_with_details(self):
        module = self._run([(0, DPKG_BEFORE, ''), (100, '', 'E: no space')])
        kwargs = module.fail_json.call_args.kwargs
        self.assertEqual(kwargs['msg'], 'apt-get purge failed')
        self.assertEqual(kwargs['rc'], 100)
        self.assertEqual(kwargs['stderr'], 'E: no space')
        module.exit_json.assert_not_called()

    def test_keep_last_zero_fails(self):
        module = self._run([], params={'keep_last': 0})
        self.assertIn('keep_last', module.fail_json.call_args.kwargs['msg'])
        module.exit_json.assert_not_called()


if __name__ == '__main__':
    unittest.main()

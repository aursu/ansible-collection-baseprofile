#!/usr/bin/python
# -*- coding: utf-8 -*-
# pyright: reportMissingImports=false
# pylint: disable=import-error
"""Functional tests exercising kernel_cleanup with a real AnsibleModule and fake apt/dpkg."""

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

from contextlib import contextmanager
import json
import os
import shutil
import stat
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from ansible.module_utils import basic
from ansible.module_utils.common.text.converters import to_bytes
from ansible_collections.aursu.baseprofile.plugins.module_utils.base import C_LOCALE_ENV
from ansible_collections.aursu.baseprofile.plugins.modules.kernel_cleanup import KernelCleanupModule

KERNELS_MOD = 'ansible_collections.aursu.general.plugins.module_utils.kernels'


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


class _FakeDebianSystem:
    """Creates executable fake dpkg-query and apt-get scripts backed by a state file."""

    def __init__(self, root_dir, packages, boot_sizes=None, fail_purge=False, stubborn_packages=()):
        self.root_dir = root_dir
        self.bin_dir = os.path.join(root_dir, 'bin')
        self.boot_dir = os.path.join(root_dir, 'boot')
        self.state_file = os.path.join(root_dir, 'dpkg_state.txt')
        self.log_file = os.path.join(root_dir, 'apt_calls.log')
        os.makedirs(self.bin_dir, exist_ok=True)
        os.makedirs(self.boot_dir, exist_ok=True)

        self.write_packages(packages)
        for filename, size in (boot_sizes or {}).items():
            with open(os.path.join(self.boot_dir, filename), 'wb') as handle:
                handle.write(b'\0' * size)

        self._write_executable(
            'dpkg-query',
            textwrap.dedent("""\
                #!/usr/bin/env python3
                import os, sys
                state = os.environ['FAKE_DPKG_STATE']
                with open(state, 'r', encoding='utf-8') as f:
                    lines = [line for line in f.read().splitlines() if line.strip()]
                if not lines:
                    sys.exit(1)
                sys.stdout.write('\\n'.join(lines) + '\\n')
            """),
        )
        self._write_executable(
            'apt-get',
            textwrap.dedent("""\
                #!/usr/bin/env python3
                import os, sys
                state = os.environ['FAKE_DPKG_STATE']
                log = os.environ['FAKE_APT_LOG']
                with open(log, 'a', encoding='utf-8') as f:
                    f.write(' '.join(sys.argv[1:]) + '\\n')
                if os.environ.get('FAKE_APT_FAIL') == '1':
                    sys.stderr.write('E: Sub-process /usr/bin/dpkg returned an error code (1)\\n')
                    sys.exit(100)
                stubborn = set(filter(None, os.environ.get('FAKE_STUBBORN_PKGS', '').split(',')))
                to_remove = set(sys.argv[3:]) - stubborn
                with open(state, 'r', encoding='utf-8') as f:
                    lines = f.read().splitlines()
                kept = [line for line in lines if line.split('\\t')[0] not in to_remove]
                with open(state, 'w', encoding='utf-8') as f:
                    f.write('\\n'.join(kept) + ('\\n' if kept else ''))
            """),
        )
        self.env_overrides = {
            'PATH': self.bin_dir + os.pathsep + os.environ.get('PATH', ''),
            'FAKE_DPKG_STATE': self.state_file,
            'FAKE_APT_LOG': self.log_file,
            'FAKE_APT_FAIL': '1' if fail_purge else '0',
            'FAKE_STUBBORN_PKGS': ','.join(stubborn_packages),
        }

    def _write_executable(self, name, script):
        path = os.path.join(self.bin_dir, name)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(script)
        os.chmod(path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    def write_packages(self, packages):
        with open(self.state_file, 'w', encoding='utf-8') as handle:
            for pkg, status in packages:
                handle.write('%s\t%s\n' % (pkg, status))

    def installed_packages(self):
        with open(self.state_file, 'r', encoding='utf-8') as handle:
            return [line.split('\t')[0] for line in handle.read().splitlines() if line.strip()]


class TestKernelCleanupFunctional(unittest.TestCase):
    """Multi-step kernel_cleanup workflows using a real AnsibleModule and fake dpkg/apt."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='baseprofile-kernel-func-')

    def tearDown(self):
        shutil.rmtree(self.root)

    @staticmethod
    def _exit_json(*args, **kwargs):
        kwargs.setdefault('changed', False)
        raise _ExitJson(kwargs)

    @staticmethod
    def _fail_json(*args, **kwargs):
        kwargs['failed'] = True
        raise _FailJson(kwargs)

    def _invoke(self, system, params, check_mode=False, running_release='7.0.0-43-generic'):
        args_payload = dict(params)
        args_payload.setdefault('boot_dir', system.boot_dir)
        args_payload['_ansible_check_mode'] = check_mode

        with patch.dict(os.environ, system.env_overrides), \
             patch('%s.os.uname' % KERNELS_MOD, return_value=('Linux', 'h', running_release, '', 'x86_64')), \
             _module_args_context(args_payload), \
             patch.object(basic.AnsibleModule, 'exit_json', side_effect=self._exit_json), \
             patch.object(basic.AnsibleModule, 'fail_json', side_effect=self._fail_json):
            try:
                module = basic.AnsibleModule(
                    argument_spec=KernelCleanupModule.ARGUMENT_SPEC,
                    supports_check_mode=True,
                )
                module.run_command_environ_update = dict(C_LOCALE_ENV)
                KernelCleanupModule(module).run()
            except _ExitJson as exc:
                return False, exc.payload
            except _FailJson as exc:
                return True, exc.payload
        raise AssertionError('module neither exited nor failed')

    def test_full_upgrade_retention_and_idempotency_workflow(self):
        packages = [
            ('linux-headers-6.17.0-9', 'ii '),
            ('linux-image-6.17.0-14-generic', 'ii '),
            ('linux-modules-6.17.0-14-generic', 'ii '),
            ('linux-image-6.17.0-20-generic', 'ii '),
            ('linux-modules-6.17.0-20-generic', 'ii '),
            ('linux-image-6.17.0-35-generic', 'ii '),
            ('linux-modules-6.17.0-35-generic', 'ii '),
            ('linux-image-7.0.0-43-generic', 'ii '),
            ('linux-modules-7.0.0-43-generic', 'ii '),
        ]
        boot_sizes = {
            'vmlinuz-6.17.0-14-generic': 1000,
            'initrd.img-6.17.0-14-generic': 2000,
            'vmlinuz-6.17.0-20-generic': 4000,
            'vmlinuz-6.17.0-35-generic': 5000,
            'vmlinuz-7.0.0-43-generic': 6000,
        }
        system = _FakeDebianSystem(self.root, packages, boot_sizes=boot_sizes)

        # 1. Check mode previews removals and exact boot bytes without purging.
        failed, check_res = self._invoke(system, {'keep_last': 2}, check_mode=True)
        self.assertFalse(failed)
        self.assertTrue(check_res['changed'])
        self.assertEqual(check_res['removed'], ['6.17.0-9', '6.17.0-14', '6.17.0-20'])
        self.assertEqual(check_res['kept'], ['6.17.0-35', '7.0.0-43'])
        self.assertEqual(check_res['boot_bytes_freed'], 7000)
        self.assertEqual(len(system.installed_packages()), 9)

        # 2. Apply purges the 3 old/leftover kernels and verifies via second dpkg-query.
        failed, apply_res = self._invoke(system, {'keep_last': 2}, check_mode=False)
        self.assertFalse(failed)
        self.assertTrue(apply_res['changed'])
        self.assertEqual(apply_res['removed'], ['6.17.0-9', '6.17.0-14', '6.17.0-20'])
        self.assertEqual(apply_res['boot_bytes_freed'], 7000)
        self.assertEqual(
            system.installed_packages(),
            [
                'linux-image-6.17.0-35-generic',
                'linux-modules-6.17.0-35-generic',
                'linux-image-7.0.0-43-generic',
                'linux-modules-7.0.0-43-generic',
            ],
        )

        # 3. Second run with same policy is idempotent.
        failed, idem_res = self._invoke(system, {'keep_last': 2}, check_mode=False)
        self.assertFalse(failed)
        self.assertFalse(idem_res['changed'])
        self.assertEqual(idem_res['removed'], [])

        # 4. latest_only=True while running 6.17.0-35 keeps BOTH running and newest (7.0.0-43).
        failed, running_old_res = self._invoke(
            system, {'latest_only': True}, check_mode=False, running_release='6.17.0-35-generic'
        )
        self.assertFalse(failed)
        self.assertFalse(running_old_res['changed'])
        self.assertEqual(running_old_res['kept'], ['6.17.0-35', '7.0.0-43'])

        # 5. Once rebooted into 7.0.0-43, latest_only=True removes 6.17.0-35.
        failed, latest_res = self._invoke(
            system, {'latest_only': True}, check_mode=False, running_release='7.0.0-43-generic'
        )
        self.assertFalse(failed)
        self.assertTrue(latest_res['changed'])
        self.assertEqual(latest_res['removed'], ['6.17.0-35'])
        self.assertEqual(latest_res['kept'], ['7.0.0-43'])

    def test_failed_apt_purge_fails_module_with_stderr(self):
        packages = [
            ('linux-image-6.17.0-14-generic', 'ii '),
            ('linux-image-7.0.0-43-generic', 'ii '),
        ]
        system = _FakeDebianSystem(self.root, packages, fail_purge=True)

        failed, res = self._invoke(system, {'latest_only': True})
        self.assertTrue(failed)
        self.assertEqual(res['msg'], 'apt-get purge failed')
        self.assertEqual(res['rc'], 100)
        self.assertIn('dpkg returned an error', res['stderr'])

    def test_stubborn_package_surviving_purge_triggers_verification_failure(self):
        packages = [
            ('linux-image-6.17.0-14-generic', 'ii '),
            ('linux-image-7.0.0-43-generic', 'ii '),
        ]
        system = _FakeDebianSystem(
            self.root,
            packages,
            stubborn_packages=('linux-image-6.17.0-14-generic',),
        )

        failed, res = self._invoke(system, {'latest_only': True})
        self.assertTrue(failed)
        self.assertIn('still installed', res['msg'])
        self.assertIn('6.17.0-14', res['msg'])


if __name__ == '__main__':
    unittest.main()

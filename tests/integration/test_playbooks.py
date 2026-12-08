#!/usr/bin/python
# -*- coding: utf-8 -*-
"""Integration tests executing real ansible-playbook runs against collection roles and modules."""

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest


def _collection_root():
    return os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


def _collections_search_path():
    """Return ANSIBLE_COLLECTIONS_PATH containing aursu.baseprofile and aursu.general."""
    repo_root = _collection_root()
    # When checked out at <root>/ansible_collections/aursu/baseprofile, <root> is 3 levels up.
    candidate = os.path.abspath(os.path.join(repo_root, '..', '..', '..'))
    paths = []
    if os.path.isdir(os.path.join(candidate, 'ansible_collections', 'aursu', 'baseprofile')):
        paths.append(candidate)
    existing = os.environ.get('ANSIBLE_COLLECTIONS_PATH') or os.environ.get('ANSIBLE_COLLECTIONS_PATHS')
    if existing:
        paths.append(existing)
    return os.pathsep.join(paths)


class TestAnsiblePlaybookIntegration(unittest.TestCase):
    """Runs real ansible-playbook against both modules and roles via AnsiballZ."""

    def setUp(self):
        self.ansible_playbook = shutil.which('ansible-playbook')
        if not self.ansible_playbook:
            self.skipTest('ansible-playbook is not installed in PATH')
        self.playbooks_dir = os.path.join(os.path.dirname(__file__), 'playbooks')
        self.tmpdir = tempfile.mkdtemp(prefix='baseprofile-integration-')

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _run_playbook(self, playbook_name, extra_vars=None, env_overrides=None):
        playbook = os.path.join(self.playbooks_dir, playbook_name)
        cmd = [self.ansible_playbook, '-i', 'localhost,', playbook]
        for key, value in (extra_vars or {}).items():
            cmd.extend(['-e', '%s=%s' % (key, value)])

        env = os.environ.copy()
        collections_path = _collections_search_path()
        if collections_path:
            env['ANSIBLE_COLLECTIONS_PATH'] = collections_path
        env['ANSIBLE_LOCALHOST_WARNING'] = 'false'
        env['ANSIBLE_INVENTORY_UNPARSED_WARNING'] = 'false'
        if env_overrides:
            env.update(env_overrides)

        proc = subprocess.run(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        return proc

    def _setup_fake_debian_tools(self):
        bin_dir = os.path.join(self.tmpdir, 'bin')
        boot_dir = os.path.join(self.tmpdir, 'boot')
        state_file = os.path.join(self.tmpdir, 'dpkg_state.txt')
        os.makedirs(bin_dir)
        os.makedirs(boot_dir)

        with open(state_file, 'w', encoding='utf-8') as handle:
            for version in ('6.17.0-14', '6.17.0-20', '6.17.0-35', '7.0.0-43'):
                handle.write('linux-image-%s-generic\tii \n' % version)
                handle.write('linux-modules-%s-generic\tii \n' % version)

        for name, size in (('vmlinuz-6.17.0-14-generic', 1024), ('vmlinuz-6.17.0-20-generic', 2048)):
            with open(os.path.join(boot_dir, name), 'wb') as handle:
                handle.write(b'k' * size)

        dpkg_script = textwrap.dedent("""\
            #!/usr/bin/env python3
            import os, sys
            with open(os.environ['FAKE_DPKG_STATE'], 'r', encoding='utf-8') as f:
                lines = [line for line in f.read().splitlines() if line.strip()]
            if not lines:
                sys.exit(1)
            sys.stdout.write('\\n'.join(lines) + '\\n')
        """)
        apt_script = textwrap.dedent("""\
            #!/usr/bin/env python3
            import os, sys
            state = os.environ['FAKE_DPKG_STATE']
            to_remove = set(sys.argv[3:])
            with open(state, 'r', encoding='utf-8') as f:
                lines = f.read().splitlines()
            kept = [line for line in lines if line.split('\\t')[0] not in to_remove]
            with open(state, 'w', encoding='utf-8') as f:
                f.write('\\n'.join(kept) + ('\\n' if kept else ''))
        """)
        for tool_name, content in (('dpkg-query', dpkg_script), ('apt-get', apt_script)):
            path = os.path.join(bin_dir, tool_name)
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(content)
            os.chmod(path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

        return bin_dir, boot_dir, state_file

    def test_kernel_cleanup_playbook_end_to_end(self):
        bin_dir, boot_dir, state_file = self._setup_fake_debian_tools()
        proc = self._run_playbook(
            'test_kernel_cleanup_role.yml',
            extra_vars={'boot_dir': boot_dir},
            env_overrides={
                'PATH': bin_dir + os.pathsep + os.environ.get('PATH', ''),
                'FAKE_DPKG_STATE': state_file,
            },
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg='ansible-playbook failed:\nSTDOUT:\n%s\nSTDERR:\n%s' % (proc.stdout, proc.stderr),
        )
        with open(state_file, 'r', encoding='utf-8') as handle:
            remaining = [line.split('\t')[0] for line in handle.read().splitlines() if line.strip()]
        self.assertEqual(
            remaining,
            [
                'linux-image-6.17.0-35-generic',
                'linux-modules-6.17.0-35-generic',
                'linux-image-7.0.0-43-generic',
                'linux-modules-7.0.0-43-generic',
            ],
        )

    def test_sysctl_playbook_end_to_end(self):
        if not os.path.isfile('/proc/sys/fs/inotify/max_user_instances'):
            self.skipTest('/proc/sys/fs/inotify/max_user_instances not available on this OS')

        can_write_sysctl_d = (
            os.geteuid() == 0
            and os.path.isdir('/etc/sysctl.d')
            and os.access('/etc/sysctl.d', os.W_OK)
        )
        proc = self._run_playbook(
            'test_sysctl_role.yml',
            extra_vars={'test_write_sysctl_d': 'true' if can_write_sysctl_d else 'false'},
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg='ansible-playbook failed:\nSTDOUT:\n%s\nSTDERR:\n%s' % (proc.stdout, proc.stderr),
        )
        self.assertFalse(os.path.exists('/etc/sysctl.d/99-baseprofile-integration-test.conf'))


if __name__ == '__main__':
    unittest.main()

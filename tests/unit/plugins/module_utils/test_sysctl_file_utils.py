#!/usr/bin/python
# -*- coding: utf-8 -*-
# pyright: reportMissingImports=false
# pylint: disable=import-error

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

import os
import shutil
import stat
import tempfile
import unittest
from unittest.mock import MagicMock

from ansible_collections.aursu.baseprofile.plugins.module_utils.base import (
    StateApplyError,
    StateReadError,
    ValidationError,
    VerificationError,
)
from ansible_collections.aursu.baseprofile.plugins.module_utils.sysctl_file import (
    AnsibleSysctlFileStore,
    FileSystemProcSysClient,
    HEADER,
    ProcSysClient,
    SysctlApplyResult,
    SysctlFileManager,
    SysctlFileRenderer,
    SysctlFileStore,
    SysctlSpec,
    SysctlState,
    SysctlValidator,
)

LONG_REASON = (
    'kind clusters on this host: containerd in a kind node fails with '
    '"failed to create inotify fd: too many open files" at the kernel default of 128.'
)


class _InMemoryProcClient(ProcSysClient):
    """Fake /proc/sys client with optional clamping behavior for unit testing."""

    def __init__(self, values, clamp=None):
        self.values = dict(values)
        self.clamp = dict(clamp or {})
        self.writes = []

    def read(self, key):
        if key not in self.values:
            raise StateReadError('%s: cannot read the running value: missing' % key)
        return self.values[key]

    def write(self, key, value):
        self.writes.append((key, value))
        self.values[key] = self.clamp.get(key, value)


class _InMemoryFileStore(SysctlFileStore):
    """Fake /etc/sysctl.d store for pure SysctlFileManager unit testing."""

    def __init__(self, initial=None, attr_changed=False):
        self.files = dict(initial or {})
        self.attr_changed = attr_changed
        self.attr_calls = []
        self.writes = []
        self.removals = []

    def path_for(self, name):
        return '/etc/sysctl.d/' + name

    def exists(self, path):
        return path in self.files

    def read(self, path):
        return self.files.get(path)

    def write_atomic(self, path, content):
        self.writes.append((path, content))
        self.files[path] = content

    def remove(self, path):
        self.removals.append(path)
        self.files.pop(path, None)

    def ensure_attributes(self, path, changed):
        self.attr_calls.append((path, changed))
        return changed or self.attr_changed


class TestSysctlValidator(unittest.TestCase):

    def test_normalize_value_collapses_tabs_newlines_and_spaces(self):
        self.assertEqual(SysctlValidator.normalize_value(512), '512')
        self.assertEqual(SysctlValidator.normalize_value('  32768\t\t60999 \n'), '32768 60999')
        self.assertEqual(SysctlValidator.normalize_value('1\n2   3'), '1 2 3')

    def test_validate_name_accepts_valid_plain_conf_names(self):
        for name in ('60-inotify.conf', '99_custom-v1.0.conf', 'a.conf', '_01.conf'):
            self.assertEqual(SysctlValidator.validate_name(name), name)

    def test_validate_name_rejects_paths_dotfiles_newlines_and_non_conf(self):
        invalid_names = (
            '../evil.conf',
            'sub/dir.conf',
            '/etc/sysctl.d/60-x.conf',
            '.conf',
            '..conf',
            '.hidden.conf',
            '60..evil.conf',
            '60-inotify',
            '60-inotify.conf\n',
            '60 inotify.conf',
            '',
            None,
            123,
        )
        for bad in invalid_names:
            with self.assertRaises(ValidationError, msg='should reject %r' % (bad,)):
                SysctlValidator.validate_name(bad)

    def test_validate_key_accepts_valid_dotted_keys(self):
        for key in (
            'fs.inotify.max_user_instances',
            'net.ipv4.conf.ens3-0.rp_filter',
            'vm.swappiness',
            'kernel.pid_max',
        ):
            self.assertEqual(SysctlValidator.validate_key(key), key)

    def test_validate_key_rejects_malformed_keys(self):
        invalid_keys = (
            'vm',
            'fs inotify',
            'fs.inotify.',
            '.fs.inotify',
            'fs..inotify',
            'fs/inotify',
            'fs.inotify.max_user_instances\n',
            'fs-0.inotify',
            '',
            123,
            None,
        )
        for bad in invalid_keys:
            with self.assertRaises(ValidationError, msg='should reject %r' % (bad,)):
                SysctlValidator.validate_key(bad)

    def test_validate_value_accepts_int_and_nonempty_str(self):
        self.assertEqual(SysctlValidator.validate_value('vm.swappiness', 0), '0')
        self.assertEqual(SysctlValidator.validate_value('vm.swappiness', 60), '60')
        self.assertEqual(
            SysctlValidator.validate_value('net.ipv4.ip_local_port_range', '32768\t60999'),
            '32768 60999',
        )

    def test_validate_value_rejects_bool_empty_nul_and_collections(self):
        for bad in (True, False, '', '   ', '\t\n', '1\x002', 3.14, None, [1], {'a': 1}):
            with self.assertRaises(ValidationError, msg='should reject %r' % (bad,)):
                SysctlValidator.validate_value('vm.swappiness', bad)

    def test_validate_settings_rejects_empty_or_non_mapping(self):
        for bad in ({}, None, ['vm.swappiness=1'], 'vm.swappiness=1'):
            with self.assertRaises(ValidationError):
                SysctlValidator.validate_settings(bad)


class TestSysctlSpecAndState(unittest.TestCase):

    def test_state_parse_rejects_unknown_state(self):
        with self.assertRaises(ValidationError):
            SysctlState.parse('reloaded')

    def test_from_params_present(self):
        spec = SysctlSpec.from_params(
            name='60-test.conf',
            state='present',
            reason='test reason',
            settings={'vm.swappiness': 10, 'fs.file-max': '100000'},
        )
        self.assertTrue(spec.is_present)
        self.assertEqual(spec.name, '60-test.conf')
        self.assertEqual(spec.settings, (('vm.swappiness', '10'), ('fs.file-max', '100000')))
        self.assertEqual(spec.settings_map, {'vm.swappiness': '10', 'fs.file-max': '100000'})

    def test_from_params_absent_ignores_settings(self):
        spec = SysctlSpec.from_params(
            name='60-test.conf',
            state='absent',
            reason=None,
            settings={'not valid': True},
        )
        self.assertFalse(spec.is_present)
        self.assertEqual(spec.reason, '')
        self.assertEqual(spec.settings, ())

    def test_from_params_rejects_non_string_reason(self):
        with self.assertRaises(ValidationError):
            SysctlSpec.from_params(
                name='60-test.conf',
                state='present',
                reason=123,
                settings={'vm.swappiness': 10},
            )


class TestSysctlFileRenderer(unittest.TestCase):

    def test_absent_renders_none(self):
        spec = SysctlSpec.from_params(name='60-x.conf', state='absent')
        self.assertIsNone(SysctlFileRenderer().render(spec))

    def test_renders_header_wrapped_reason_and_settings(self):
        spec = SysctlSpec.from_params(
            name='60-x.conf',
            reason=LONG_REASON,
            settings={'fs.inotify.max_user_instances': 512, 'fs.inotify.max_user_watches': 253727},
        )
        text = SysctlFileRenderer().render(spec)
        self.assertTrue(text.endswith('\n'))
        lines = text.splitlines()
        self.assertEqual(lines[0], HEADER)
        comment_lines = lines[1:-2]
        self.assertGreaterEqual(len(comment_lines), 2)
        self.assertTrue(all(line.startswith('# ') and len(line) <= 78 for line in comment_lines))
        self.assertEqual(
            lines[-2:],
            ['fs.inotify.max_user_instances = 512', 'fs.inotify.max_user_watches = 253727'],
        )

    def test_empty_or_whitespace_reason_omits_comment_lines(self):
        for reason in ('', '   \n\t  '):
            spec = SysctlSpec.from_params(name='60-x.conf', reason=reason, settings={'vm.swappiness': 10})
            lines = SysctlFileRenderer().render(spec).splitlines()
            self.assertEqual(lines, [HEADER, 'vm.swappiness = 10'])

    def test_multiline_reason_wraps_consistently_with_textwrap(self):
        spec = SysctlSpec.from_params(
            name='60-x.conf',
            reason='Line one.\nLine two.',
            settings={'vm.swappiness': 10},
        )
        lines = SysctlFileRenderer().render(spec).splitlines()
        self.assertEqual(lines, [HEADER, '# Line one. Line two.', 'vm.swappiness = 10'])


class TestFileSystemProcSysClient(unittest.TestCase):

    def setUp(self):
        self.proc = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.proc)

    def _seed(self, key, value):
        path = os.path.join(self.proc, *key.split('.'))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(value)
        return path

    def test_read_normalizes_tabs_and_trailing_newline(self):
        self._seed('net.ipv4.ip_local_port_range', '32768\t60999\n')
        client = FileSystemProcSysClient(proc_dir=self.proc)
        self.assertEqual(client.read('net.ipv4.ip_local_port_range'), '32768 60999')

    def test_read_missing_key_raises_state_read_error(self):
        client = FileSystemProcSysClient(proc_dir=self.proc)
        with self.assertRaises(StateReadError) as ctx:
            client.read('fs.inotify.does_not_exist')
        self.assertIn('does_not_exist', ctx.exception.msg)

    def test_write_and_verify_succeeds(self):
        path = self._seed('fs.inotify.max_user_instances', '128\n')
        client = FileSystemProcSysClient(proc_dir=self.proc)
        client.apply_and_verify('fs.inotify.max_user_instances', '512')
        with open(path, 'r', encoding='utf-8') as handle:
            self.assertEqual(handle.read(), '512')

    def test_write_failure_raises_state_apply_error(self):
        client = FileSystemProcSysClient(proc_dir=self.proc)
        with self.assertRaises(StateApplyError) as ctx:
            client.write('fs.inotify.missing', '512')
        self.assertIn('refused', ctx.exception.msg)

    def test_clamped_value_raises_verification_error(self):
        client = _InMemoryProcClient(
            {'fs.inotify.max_user_instances': '128'},
            clamp={'fs.inotify.max_user_instances': '1024'},
        )
        with self.assertRaises(VerificationError) as ctx:
            client.apply_and_verify('fs.inotify.max_user_instances', '512')
        self.assertIn('holds', ctx.exception.msg)
        self.assertIn('1024', ctx.exception.msg)


class TestAnsibleSysctlFileStore(unittest.TestCase):

    def setUp(self):
        self.conf = tempfile.mkdtemp()
        self.module = MagicMock()
        self.module.atomic_move.side_effect = os.replace
        self.module.load_file_common_arguments.side_effect = lambda args: args
        self.module.set_fs_attributes_if_different.side_effect = lambda args, changed: changed
        self.store = AnsibleSysctlFileStore(self.module, conf_dir=self.conf)

    def tearDown(self):
        shutil.rmtree(self.conf)

    def test_read_missing_returns_none(self):
        self.assertIsNone(self.store.read(self.store.path_for('60-none.conf')))

    def test_write_atomic_sets_0644_and_writes_content(self):
        path = self.store.path_for('60-ok.conf')
        self.store.write_atomic(path, 'vm.swappiness = 10\n')
        self.assertEqual(self.store.read(path), 'vm.swappiness = 10\n')
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode, 0o644)

    def test_write_atomic_cleans_up_temp_file_on_move_failure(self):
        self.module.atomic_move.side_effect = OSError('disk full')
        path = self.store.path_for('60-fail.conf')
        with self.assertRaises(StateApplyError):
            self.store.write_atomic(path, 'vm.swappiness = 10\n')
        self.assertEqual(os.listdir(self.conf), [])

    def test_write_atomic_missing_conf_dir_raises_state_apply_error(self):
        store = AnsibleSysctlFileStore(self.module, conf_dir=os.path.join(self.conf, 'nonexistent'))
        with self.assertRaises(StateApplyError):
            store.write_atomic(store.path_for('60-x.conf'), 'vm.swappiness = 10\n')

    def test_remove_deletes_file_and_raises_on_error(self):
        path = self.store.path_for('60-rm.conf')
        self.store.write_atomic(path, 'content\n')
        self.store.remove(path)
        self.assertFalse(os.path.exists(path))
        with self.assertRaises(StateApplyError):
            self.store.remove(path)

    def test_ensure_attributes_passes_canonical_owner_group_mode(self):
        path = self.store.path_for('60-attr.conf')
        self.module.set_fs_attributes_if_different.side_effect = None
        self.module.set_fs_attributes_if_different.return_value = True
        changed = self.store.ensure_attributes(path, False)
        self.assertTrue(changed)
        self.module.load_file_common_arguments.assert_called_once_with({
            'path': path, 'owner': 'root', 'group': 'root', 'mode': '0644',
        })


class TestSysctlFileManager(unittest.TestCase):

    def test_create_and_reconcile_only_drifted_keys(self):
        store = _InMemoryFileStore()
        proc = _InMemoryProcClient({
            'fs.inotify.max_user_instances': '128',
            'fs.inotify.max_user_watches': '253727',
        })
        manager = SysctlFileManager(store, proc)
        spec = SysctlSpec.from_params(
            name='60-inotify.conf',
            reason='kind',
            settings={'fs.inotify.max_user_instances': 512, 'fs.inotify.max_user_watches': 253727},
        )

        result = manager.apply(spec, check_mode=False)

        self.assertTrue(result.changed)
        self.assertTrue(result.file_changed)
        self.assertEqual(result.changed_keys, ('fs.inotify.max_user_instances',))
        self.assertEqual(proc.writes, [('fs.inotify.max_user_instances', '512')])
        self.assertEqual(len(result.build_diff()), 2)

    def test_comment_only_change_rewrites_file_without_touching_kernel(self):
        renderer = SysctlFileRenderer()
        initial_spec = SysctlSpec.from_params(
            name='60-x.conf', reason='old reason', settings={'vm.swappiness': 10}
        )
        store = _InMemoryFileStore({'/etc/sysctl.d/60-x.conf': renderer.render(initial_spec)})
        proc = _InMemoryProcClient({'vm.swappiness': '10'})
        manager = SysctlFileManager(store, proc, renderer)

        updated_spec = SysctlSpec.from_params(
            name='60-x.conf', reason='new reason', settings={'vm.swappiness': 10}
        )
        result = manager.apply(updated_spec, check_mode=False)

        self.assertTrue(result.changed)
        self.assertTrue(result.file_changed)
        self.assertEqual(result.changed_keys, ())
        self.assertEqual(proc.writes, [])
        self.assertEqual(len(result.build_diff()), 1)

    def test_drift_only_writes_kernel_without_rewriting_file(self):
        renderer = SysctlFileRenderer()
        spec = SysctlSpec.from_params(name='60-x.conf', reason='r', settings={'vm.swappiness': 10})
        store = _InMemoryFileStore({'/etc/sysctl.d/60-x.conf': renderer.render(spec)})
        proc = _InMemoryProcClient({'vm.swappiness': '60'})
        manager = SysctlFileManager(store, proc, renderer)

        result = manager.apply(spec, check_mode=False)

        self.assertTrue(result.changed)
        self.assertFalse(result.file_changed)
        self.assertEqual(store.writes, [])
        self.assertEqual(result.changed_keys, ('vm.swappiness',))
        self.assertEqual(proc.writes, [('vm.swappiness', '10')])

    def test_check_mode_new_file_does_not_mutate_or_check_attributes(self):
        store = _InMemoryFileStore()
        proc = _InMemoryProcClient({'vm.swappiness': '60'})
        manager = SysctlFileManager(store, proc)
        spec = SysctlSpec.from_params(name='60-x.conf', settings={'vm.swappiness': 10})

        result = manager.apply(spec, check_mode=True)

        self.assertTrue(result.changed)
        self.assertTrue(result.file_changed)
        self.assertEqual(result.changed_keys, ('vm.swappiness',))
        self.assertEqual(store.writes, [])
        self.assertEqual(store.attr_calls, [])
        self.assertEqual(proc.writes, [])

    def test_check_mode_existing_file_reports_attribute_drift(self):
        renderer = SysctlFileRenderer()
        spec = SysctlSpec.from_params(name='60-x.conf', settings={'vm.swappiness': 10})
        store = _InMemoryFileStore(
            {'/etc/sysctl.d/60-x.conf': renderer.render(spec)},
            attr_changed=True,
        )
        proc = _InMemoryProcClient({'vm.swappiness': '10'})
        manager = SysctlFileManager(store, proc, renderer)

        result = manager.apply(spec, check_mode=True)

        self.assertTrue(result.changed)
        self.assertTrue(result.file_changed)
        self.assertEqual(len(store.attr_calls), 1)

    def test_absent_removes_existing_and_is_idempotent_when_missing(self):
        store = _InMemoryFileStore({'/etc/sysctl.d/60-x.conf': 'vm.swappiness = 10\n'})
        proc = _InMemoryProcClient({})
        manager = SysctlFileManager(store, proc)
        spec = SysctlSpec.from_params(name='60-x.conf', state='absent')

        first = manager.apply(spec, check_mode=False)
        self.assertTrue(first.changed)
        self.assertTrue(first.file_changed)
        self.assertEqual(store.removals, ['/etc/sysctl.d/60-x.conf'])

        second = manager.apply(spec, check_mode=False)
        self.assertFalse(second.changed)
        self.assertFalse(second.file_changed)
        self.assertEqual(len(store.removals), 1)

    def test_absent_check_mode_does_not_delete_file(self):
        store = _InMemoryFileStore({'/etc/sysctl.d/60-x.conf': 'vm.swappiness = 10\n'})
        proc = _InMemoryProcClient({})
        manager = SysctlFileManager(store, proc)
        spec = SysctlSpec.from_params(name='60-x.conf', state='absent')

        result = manager.apply(spec, check_mode=True)
        self.assertTrue(result.changed)
        self.assertTrue(result.file_changed)
        self.assertEqual(store.removals, [])
        self.assertTrue(store.exists('/etc/sysctl.d/60-x.conf'))

    def test_unknown_key_fails_before_writing_file_or_other_keys(self):
        store = _InMemoryFileStore()
        proc = _InMemoryProcClient({'vm.swappiness': '60'})
        manager = SysctlFileManager(store, proc)
        spec = SysctlSpec.from_params(
            name='60-x.conf',
            settings={'vm.swappiness': 10, 'fs.inotify.missing': 1},
        )

        with self.assertRaises(StateReadError):
            manager.apply(spec, check_mode=False)

        self.assertEqual(store.writes, [])
        self.assertEqual(proc.writes, [])

    def test_result_to_dict_structure(self):
        res = SysctlApplyResult(
            path='/etc/sysctl.d/60-x.conf',
            file_changed=False,
            changed_keys=('vm.swappiness',),
            before_content='a',
            after_content='a',
            running_before=(('vm.swappiness', '60'),),
            desired_settings=(('vm.swappiness', '10'),),
        )
        payload = res.to_result_dict()
        self.assertTrue(payload['changed'])
        self.assertFalse(payload['file_changed'])
        self.assertEqual(payload['changed_keys'], ['vm.swappiness'])
        self.assertEqual(payload['path'], '/etc/sysctl.d/60-x.conf')
        self.assertEqual(len(payload['diff']), 2)
        self.assertEqual(payload['diff'][1]['before'], 'vm.swappiness = 60\n')
        self.assertEqual(payload['diff'][1]['after'], 'vm.swappiness = 10\n')


if __name__ == '__main__':
    unittest.main()

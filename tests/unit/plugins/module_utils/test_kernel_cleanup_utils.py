#!/usr/bin/python
# -*- coding: utf-8 -*-
# pyright: reportMissingImports=false
# pylint: disable=import-error

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

import unittest
from unittest.mock import MagicMock, patch

from ansible_collections.aursu.baseprofile.plugins.module_utils.base import (
    CommandResult,
    CommandRunner,
    StateApplyError,
    ValidationError,
    VerificationError,
)
from ansible_collections.aursu.baseprofile.plugins.module_utils.kernel_cleanup import (
    AptPackagePurger,
    CleanupPlan,
    DebianKernelInventoryReader,
    KernelCleanupService,
    KernelInventoryReader,
    KernelRecord,
    PackagePurger,
    RetentionPolicy,
)


def make_record(version, running=False, image=True, packages=None, boot_bytes=100, latest=False):
    releases = ('%s-generic' % version,) if image else ()
    pkgs = tuple(packages) if packages is not None else ('linux-image-%s-generic' % version,)
    return KernelRecord(
        version=version,
        releases=releases,
        packages=pkgs,
        running=running,
        latest=latest,
        boot_bytes=boot_bytes,
    )


FOUR = (
    make_record('6.17.0-14', boot_bytes=100),
    make_record('6.17.0-20', boot_bytes=120),
    make_record('6.17.0-35', boot_bytes=130),
    make_record('7.0.0-43', running=True, latest=True, boot_bytes=140),
)


class _StubInventoryReader(KernelInventoryReader):
    """In-memory inventory reader returning scripted snapshots in sequence."""

    def __init__(self, snapshots):
        self._snapshots = list(snapshots)
        self.calls = 0

    def collect(self):
        self.calls += 1
        return list(self._snapshots.pop(0))


class _RecordingPurger(PackagePurger):
    """Records purge calls and optionally raises a scripted error."""

    def __init__(self, error=None):
        self.purged_batches = []
        self._error = error

    def purge(self, packages):
        self.purged_batches.append(list(packages))
        if self._error is not None:
            raise self._error


class _StubCommandRunner(CommandRunner):
    """In-memory command runner for AptPackagePurger tests."""

    def __init__(self, result, bin_path='/usr/bin/apt-get'):
        self._result = result
        self._bin_path = bin_path
        self.commands = []

    def find_executable(self, name, required=True):
        return self._bin_path

    def run(self, command, environ_update=None):
        self.commands.append((list(command), dict(environ_update or {})))
        return self._result


class TestKernelRecord(unittest.TestCase):

    def test_from_inventory_dict_normalizes_fields(self):
        record = KernelRecord.from_inventory_dict({
            'version': '6.17.0-35',
            'releases': ['6.17.0-35-generic'],
            'packages': ['linux-image-6.17.0-35-generic', 'linux-modules-6.17.0-35-generic'],
            'running': True,
            'latest': False,
            'boot_bytes': 1048576,
        })
        self.assertEqual(record.version, '6.17.0-35')
        self.assertEqual(record.releases, ('6.17.0-35-generic',))
        self.assertEqual(len(record.packages), 2)
        self.assertTrue(record.running)
        self.assertFalse(record.latest)
        self.assertTrue(record.is_bootable)
        self.assertEqual(record.boot_bytes, 1048576)

    def test_is_bootable_false_without_releases(self):
        record = make_record('6.17.0-9', image=False)
        self.assertFalse(record.is_bootable)

    def test_record_is_immutable(self):
        record = make_record('6.17.0-14')
        with self.assertRaises(Exception):
            record.version = '7.0.0-1'


class TestCleanupPlan(unittest.TestCase):

    def test_result_projection_sorts_and_deduplicates_packages(self):
        r1 = make_record('6.17.0-14', packages=('pkg-b', 'pkg-shared'), boot_bytes=50)
        r2 = make_record('6.17.0-20', packages=('pkg-a', 'pkg-shared'), boot_bytes=75)
        kept = (make_record('7.0.0-43', running=True, boot_bytes=200),)
        plan = CleanupPlan(kept=kept, removed=(r1, r2))

        self.assertTrue(plan.changed)
        self.assertEqual(plan.kept_versions, ['7.0.0-43'])
        self.assertEqual(plan.removed_versions, ['6.17.0-14', '6.17.0-20'])
        self.assertEqual(plan.removed_packages, ['pkg-a', 'pkg-b', 'pkg-shared'])
        self.assertEqual(plan.boot_bytes_freed, 125)
        self.assertEqual(
            plan.to_result_dict(),
            {
                'changed': True,
                'kept': ['7.0.0-43'],
                'removed': ['6.17.0-14', '6.17.0-20'],
                'removed_packages': ['pkg-a', 'pkg-b', 'pkg-shared'],
                'boot_bytes_freed': 125,
            },
        )

    def test_empty_removed_reports_no_change(self):
        plan = CleanupPlan(kept=FOUR, removed=())
        self.assertFalse(plan.changed)
        self.assertEqual(plan.removed_packages, [])
        self.assertEqual(plan.boot_bytes_freed, 0)


class TestRetentionPolicy(unittest.TestCase):

    def test_keep_last_two(self):
        plan = RetentionPolicy(False, 2).plan(FOUR)
        self.assertEqual(plan.kept_versions, ['6.17.0-35', '7.0.0-43'])
        self.assertEqual(plan.removed_versions, ['6.17.0-14', '6.17.0-20'])

    def test_latest_only_wins_over_keep_last(self):
        policy = RetentionPolicy(True, 5)
        self.assertTrue(policy.latest_only)
        self.assertEqual(policy.keep_count, 1)
        plan = policy.plan(FOUR)
        self.assertEqual(plan.kept_versions, ['7.0.0-43'])
        self.assertEqual(plan.removed_versions, ['6.17.0-14', '6.17.0-20', '6.17.0-35'])

    def test_running_kernel_is_kept_even_when_oldest(self):
        kernels = (
            make_record('6.17.0-14', running=True),
            make_record('6.17.0-20'),
            make_record('6.17.0-35'),
            make_record('7.0.0-43'),
        )
        plan = RetentionPolicy(True, 1).plan(kernels)
        self.assertEqual(plan.kept_versions, ['6.17.0-14', '7.0.0-43'])
        self.assertEqual(plan.removed_versions, ['6.17.0-20', '6.17.0-35'])

    def test_leftovers_without_an_image_are_removed(self):
        kernels = (make_record('6.17.0-9', image=False),) + FOUR
        plan = RetentionPolicy(False, 2).plan(kernels)
        self.assertIn('6.17.0-9', plan.removed_versions)
        self.assertEqual(plan.kept_versions, ['6.17.0-35', '7.0.0-43'])

    def test_nothing_is_removed_without_a_bootable_kernel(self):
        kernels = (make_record('6.17.0-9', image=False), make_record('6.17.0-10', image=False))
        plan = RetentionPolicy(True, 1).plan(kernels)
        self.assertEqual(plan.kept, kernels)
        self.assertEqual(plan.removed, ())

    def test_empty_inventory_removes_nothing(self):
        plan = RetentionPolicy(False, 2).plan(())
        self.assertEqual(plan.kept, ())
        self.assertEqual(plan.removed, ())
        self.assertFalse(plan.changed)

    def test_fewer_kernels_than_keep_last_removes_nothing(self):
        plan = RetentionPolicy(False, 10).plan(FOUR)
        self.assertEqual(plan.removed, ())
        self.assertEqual(plan.kept, FOUR)

    def test_accepts_raw_inventory_dicts(self):
        raw = [
            {'version': '6.17.0-14', 'releases': ['6.17.0-14-generic'], 'packages': ['p1'],
             'running': False, 'latest': False, 'boot_bytes': 10},
            {'version': '7.0.0-43', 'releases': ['7.0.0-43-generic'], 'packages': ['p2'],
             'running': True, 'latest': True, 'boot_bytes': 20},
        ]
        plan = RetentionPolicy(True, 1).plan(raw)
        self.assertEqual(plan.kept_versions, ['7.0.0-43'])
        self.assertEqual(plan.removed_versions, ['6.17.0-14'])

    def test_invalid_keep_last_values_raise_validation_error(self):
        for bad in (0, -1, True, False, '2', None):
            with self.assertRaises(ValidationError):
                RetentionPolicy(False, bad)
            with self.assertRaises(ValueError):
                RetentionPolicy(False, bad)

    def test_invalid_latest_only_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            RetentionPolicy('yes', 2)

    def test_keep_last_is_ignored_when_latest_only(self):
        policy = RetentionPolicy(True, 0)
        self.assertEqual(policy.keep_count, 1)


class TestDebianKernelInventoryReader(unittest.TestCase):

    def test_collect_converts_dicts_to_kernel_records(self):
        raw = [{
            'version': '7.0.0-43',
            'releases': ['7.0.0-43-generic'],
            'packages': ['linux-image-7.0.0-43-generic'],
            'running': True,
            'latest': True,
            'boot_bytes': 512,
        }]
        with patch(
            'ansible_collections.aursu.baseprofile.plugins.module_utils.kernel_cleanup.DebianKernelInventory'
        ) as inv_cls:
            inv_cls.return_value.collect.return_value = raw
            reader = DebianKernelInventoryReader(MagicMock(), boot_dir='/custom/boot')
            records = reader.collect()

        inv_cls.assert_called_once()
        self.assertEqual(inv_cls.call_args.kwargs, {'boot_dir': '/custom/boot'})
        self.assertEqual(len(records), 1)
        self.assertIsInstance(records[0], KernelRecord)
        self.assertEqual(records[0].version, '7.0.0-43')


class TestAptPackagePurger(unittest.TestCase):

    def test_purges_packages_noninteractively(self):
        runner = _StubCommandRunner(CommandResult(rc=0, stdout='ok', stderr=''))
        purger = AptPackagePurger(runner)

        purger.purge(['linux-image-6.17.0-14-generic', 'linux-modules-6.17.0-14-generic'])

        self.assertEqual(len(runner.commands), 1)
        cmd, env = runner.commands[0]
        self.assertEqual(
            cmd,
            ['/usr/bin/apt-get', '-y', 'purge',
             'linux-image-6.17.0-14-generic', 'linux-modules-6.17.0-14-generic'],
        )
        self.assertEqual(env, {'DEBIAN_FRONTEND': 'noninteractive'})

    def test_empty_package_list_does_not_invoke_command(self):
        runner = _StubCommandRunner(CommandResult(rc=0, stdout='', stderr=''))
        AptPackagePurger(runner).purge([])
        self.assertEqual(runner.commands, [])

    def test_nonzero_exit_raises_state_apply_error_with_details(self):
        runner = _StubCommandRunner(CommandResult(rc=100, stdout='out', stderr='E: no space'))
        with self.assertRaises(StateApplyError) as ctx:
            AptPackagePurger(runner).purge(['linux-image-6.17.0-14-generic'])

        self.assertEqual(ctx.exception.msg, 'apt-get purge failed')
        self.assertEqual(ctx.exception.details['rc'], 100)
        self.assertEqual(ctx.exception.details['stdout'], 'out')
        self.assertEqual(ctx.exception.details['stderr'], 'E: no space')
        self.assertEqual(ctx.exception.details['packages'], ['linux-image-6.17.0-14-generic'])


class TestKernelCleanupService(unittest.TestCase):

    def test_execute_purges_and_verifies_in_order(self):
        inventory = _StubInventoryReader([FOUR, FOUR[2:]])
        purger = _RecordingPurger()
        service = KernelCleanupService(RetentionPolicy(False, 2), inventory, purger)

        plan = service.execute(check_mode=False)

        self.assertEqual(inventory.calls, 2)
        self.assertEqual(len(purger.purged_batches), 1)
        self.assertEqual(
            purger.purged_batches[0],
            ['linux-image-6.17.0-14-generic', 'linux-image-6.17.0-20-generic'],
        )
        self.assertEqual(plan.removed_versions, ['6.17.0-14', '6.17.0-20'])
        self.assertEqual(plan.boot_bytes_freed, 220)

    def test_check_mode_skips_purge_and_second_inventory_read(self):
        inventory = _StubInventoryReader([FOUR])
        purger = _RecordingPurger()
        service = KernelCleanupService(RetentionPolicy(False, 2), inventory, purger)

        plan = service.execute(check_mode=True)

        self.assertEqual(inventory.calls, 1)
        self.assertEqual(purger.purged_batches, [])
        self.assertTrue(plan.changed)
        self.assertEqual(plan.removed_versions, ['6.17.0-14', '6.17.0-20'])

    def test_no_removals_skips_purge_and_verify(self):
        inventory = _StubInventoryReader([FOUR[2:]])
        purger = _RecordingPurger()
        service = KernelCleanupService(RetentionPolicy(False, 2), inventory, purger)

        plan = service.execute(check_mode=False)

        self.assertEqual(inventory.calls, 1)
        self.assertEqual(purger.purged_batches, [])
        self.assertFalse(plan.changed)

    def test_removed_kernel_without_packages_skips_purge_but_still_verifies(self):
        kernels = (
            make_record('6.17.0-9', image=False, packages=()),
            make_record('7.0.0-43', running=True),
        )
        inventory = _StubInventoryReader([kernels, (kernels[1],)])
        purger = _RecordingPurger()
        service = KernelCleanupService(RetentionPolicy(True, 1), inventory, purger)

        plan = service.execute(check_mode=False)

        self.assertEqual(purger.purged_batches, [])
        self.assertEqual(inventory.calls, 2)
        self.assertEqual(plan.removed_versions, ['6.17.0-9'])

    def test_verification_failure_preserves_oldest_first_numeric_order(self):
        kernels = (
            make_record('6.17.0-9'),
            make_record('6.17.0-14'),
            make_record('7.0.0-43', running=True),
        )
        inventory = _StubInventoryReader([kernels, kernels])
        purger = _RecordingPurger()
        service = KernelCleanupService(RetentionPolicy(True, 1), inventory, purger)

        with self.assertRaises(VerificationError) as ctx:
            service.execute(check_mode=False)

        self.assertEqual(
            ctx.exception.msg,
            'kernels still installed after purge: 6.17.0-9, 6.17.0-14',
        )

    def test_purge_failure_aborts_before_verification(self):
        inventory = _StubInventoryReader([FOUR])
        purger = _RecordingPurger(error=StateApplyError('apt-get purge failed', rc=1))
        service = KernelCleanupService(RetentionPolicy(False, 2), inventory, purger)

        with self.assertRaises(StateApplyError):
            service.execute(check_mode=False)
        self.assertEqual(inventory.calls, 1)


if __name__ == '__main__':
    unittest.main()

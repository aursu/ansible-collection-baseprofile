# -*- coding: utf-8 -*-
# Copyright (c) 2026 Alexander Ursu <alexander.ursu@gmail.com>
# MIT License (see LICENSE file or https://opensource.org/licenses/MIT)
# SPDX-License-Identifier: MIT
"""OOP domain model for kernel retention policy and cleanup execution."""

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple, Union

from ansible_collections.aursu.baseprofile.plugins.module_utils.base import (
    CommandRunner,
    StateApplyError,
    ValidationError,
    VerificationError,
)
from ansible_collections.aursu.general.plugins.module_utils.kernels import DebianKernelInventory


@dataclass(frozen=True)
class KernelRecord:
    """Immutable view of one installed kernel version from the host inventory."""

    version: str
    releases: Tuple[str, ...] = ()
    packages: Tuple[str, ...] = ()
    running: bool = False
    latest: bool = False
    boot_bytes: int = 0

    @property
    def is_bootable(self):
        # type: () -> bool
        return bool(self.releases)

    @classmethod
    def from_inventory_dict(cls, data):
        # type: (Mapping[str, Any]) -> KernelRecord
        return cls(
            version=str(data['version']),
            releases=tuple(data.get('releases', ())),
            packages=tuple(data.get('packages', ())),
            running=bool(data.get('running', False)),
            latest=bool(data.get('latest', False)),
            boot_bytes=int(data.get('boot_bytes', 0)),
        )


@dataclass(frozen=True)
class CleanupPlan:
    """Immutable decision splitting installed kernels into kept and removed."""

    kept: Tuple[KernelRecord, ...]
    removed: Tuple[KernelRecord, ...]

    @property
    def changed(self):
        # type: () -> bool
        return bool(self.removed)

    @property
    def kept_versions(self):
        # type: () -> List[str]
        return [kernel.version for kernel in self.kept]

    @property
    def removed_versions(self):
        # type: () -> List[str]
        return [kernel.version for kernel in self.removed]

    @property
    def removed_packages(self):
        # type: () -> List[str]
        return sorted({
            package
            for kernel in self.removed
            for package in kernel.packages
        })

    @property
    def boot_bytes_freed(self):
        # type: () -> int
        return sum(kernel.boot_bytes for kernel in self.removed)

    def to_result_dict(self):
        # type: () -> Dict[str, Any]
        return {
            'changed': self.changed,
            'kept': self.kept_versions,
            'removed': self.removed_versions,
            'removed_packages': self.removed_packages,
            'boot_bytes_freed': self.boot_bytes_freed,
        }


class RetentionPolicy:
    """Selects which kernels to keep: the newest N bootable and the running one."""

    def __init__(self, latest_only=False, keep_last=2):
        # type: (bool, int) -> None
        if not isinstance(latest_only, bool):
            raise ValidationError('latest_only must be a boolean, got %r' % (latest_only,))
        if not latest_only:
            if isinstance(keep_last, bool) or not isinstance(keep_last, int) or keep_last < 1:
                raise ValidationError('keep_last must be at least 1, got %r' % (keep_last,))
        self._latest_only = latest_only
        self._keep_count = 1 if latest_only else keep_last

    @property
    def latest_only(self):
        # type: () -> bool
        return self._latest_only

    @property
    def keep_count(self):
        # type: () -> int
        return self._keep_count

    @staticmethod
    def _coerce(kernels):
        # type: (Iterable[Union[KernelRecord, Mapping[str, Any]]]) -> Tuple[KernelRecord, ...]
        records = []
        for item in kernels:
            if isinstance(item, KernelRecord):
                records.append(item)
            else:
                records.append(KernelRecord.from_inventory_dict(item))
        return tuple(records)

    def plan(self, kernels):
        # type: (Iterable[Union[KernelRecord, Mapping[str, Any]]]) -> CleanupPlan
        """Split an oldest-first inventory into kept and removed kernels."""
        records = self._coerce(kernels)
        bootable = [kernel for kernel in records if kernel.is_bootable]
        if not bootable:
            return CleanupPlan(kept=records, removed=())

        keep_versions = {kernel.version for kernel in bootable[-self._keep_count:]}
        keep_versions.update(kernel.version for kernel in records if kernel.running)

        kept = tuple(kernel for kernel in records if kernel.version in keep_versions)
        removed = tuple(kernel for kernel in records if kernel.version not in keep_versions)
        return CleanupPlan(kept=kept, removed=removed)


class KernelInventoryReader(ABC):
    """Abstract source of installed kernels on the host."""

    @abstractmethod
    def collect(self):
        # type: () -> List[KernelRecord]
        """Return installed kernels ordered oldest-first."""


class DebianKernelInventoryReader(KernelInventoryReader):
    """Inventory reader backed by aursu.general's DebianKernelInventory."""

    def __init__(self, module, boot_dir='/boot'):
        # type: (Any, str) -> None
        self._inventory = DebianKernelInventory(module, boot_dir=boot_dir)

    def collect(self):
        # type: () -> List[KernelRecord]
        return [
            KernelRecord.from_inventory_dict(entry)
            for entry in self._inventory.collect()
        ]


class PackagePurger(ABC):
    """Abstract strategy for purging packages belonging to removed kernels."""

    @abstractmethod
    def purge(self, packages):
        # type: (Sequence[str]) -> None
        """Purge the given package names or raise StateApplyError."""


class AptPackagePurger(PackagePurger):
    """Purges Debian/Ubuntu kernel packages via non-interactive apt-get purge."""

    NONINTERACTIVE_ENV = {'DEBIAN_FRONTEND': 'noninteractive'}

    def __init__(self, runner):
        # type: (CommandRunner) -> None
        self._runner = runner

    def purge(self, packages):
        # type: (Sequence[str]) -> None
        package_list = list(packages)
        if not package_list:
            return
        apt_get = self._runner.find_executable('apt-get', required=True)
        command = [apt_get, '-y', 'purge'] + package_list
        result = self._runner.run(command, environ_update=self.NONINTERACTIVE_ENV)
        if not result.succeeded:
            raise StateApplyError(
                'apt-get purge failed',
                rc=result.rc,
                stdout=result.stdout,
                stderr=result.stderr,
                packages=package_list,
            )


class KernelCleanupService:
    """Orchestrates reading kernels, planning cleanup, purging, and verifying."""

    def __init__(self, policy, inventory, purger):
        # type: (RetentionPolicy, KernelInventoryReader, PackagePurger) -> None
        self._policy = policy
        self._inventory = inventory
        self._purger = purger

    def verify_removed(self, removed):
        # type: (Sequence[KernelRecord]) -> None
        current_versions = {kernel.version for kernel in self._inventory.collect()}
        still_installed = [
            kernel.version
            for kernel in removed
            if kernel.version in current_versions
        ]
        if still_installed:
            raise VerificationError(
                'kernels still installed after purge: %s' % ', '.join(still_installed)
            )

    def execute(self, check_mode=False):
        # type: (bool) -> CleanupPlan
        plan = self._policy.plan(self._inventory.collect())
        if plan.removed and not check_mode:
            packages = plan.removed_packages
            if packages:
                self._purger.purge(packages)
            self.verify_removed(plan.removed)
        return plan

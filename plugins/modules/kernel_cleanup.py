#!/usr/bin/python
# -*- coding: utf-8 -*-

#  Copyright (c) 2026 Alexander Ursu <alexander.ursu@gmail.com>
#  MIT License (see LICENSE file or https://opensource.org/licenses/MIT)
#  SPDX-License-Identifier: MIT

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

DOCUMENTATION = r"""
module: kernel_cleanup

short_description: Remove old kernels by a retention policy

version_added: "1.0.0"

description:
  - Keeps the newest kernels and the running one, and purges every package of every other
    kernel - image, modules, headers, tools, whatever carries its ABI version.
  - Reads the installed kernels itself, at the moment it acts, through
    C(aursu.general.plugins.module_utils.kernels); it never takes them from a previous task.
  - The running kernel is never removed, whatever the policy says.
  - Kernels whose packages carry no image (leftover headers or tools) are removed unless their
    version is kept.
  - When no installed kernel has an image, nothing is removed - there is nothing to measure
    "newest" against.
  - After removing, reads the inventory again and fails if a removed kernel is still installed.
  - Debian and Ubuntu (C(apt-get purge)) for now.

options:
  latest_only:
    description:
      - Keep only the newest kernel (and the running one). Takes precedence over O(keep_last).
    type: bool
    default: false
  keep_last:
    description:
      - Number of newest kernels with an image to keep, in addition to the running one.
      - Ignored when O(latest_only=true).
    type: int
    default: 2
  boot_dir:
    description:
      - Directory holding the kernel images; used to report the space freed.
    type: path
    default: /boot

notes:
  - Supports check mode, reporting what would be removed.
  - Kernel ordering is numeric on the ABI version (6.17.0-9 before 6.17.0-14).

author:
  - Alexander Ursu (@aursu)
"""

EXAMPLES = r"""
- name: Keep the newest kernel and the running one
  aursu.baseprofile.kernel_cleanup:
    latest_only: true

- name: Keep the two newest kernels and the running one
  aursu.baseprofile.kernel_cleanup:
    keep_last: 2
"""

RETURN = r"""
kept:
  description: Versions kept, oldest first.
  returned: always
  type: list
  elements: str
  sample: [6.17.0-35, 7.0.0-43]
removed:
  description: Versions removed (or, in check mode, that would be), oldest first.
  returned: always
  type: list
  elements: str
  sample: [6.17.0-14, 6.17.0-20]
removed_packages:
  description: Every package purged.
  returned: always
  type: list
  elements: str
boot_bytes_freed:
  description: Size of the removed kernels' files in O(boot_dir).
  returned: always
  type: int
"""

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.aursu.baseprofile.plugins.module_utils.base import (
    AnsibleCommandRunner,
    BaseModule,
    C_LOCALE_ENV,
)
from ansible_collections.aursu.baseprofile.plugins.module_utils.kernel_cleanup import (
    AptPackagePurger,
    DebianKernelInventoryReader,
    KernelCleanupService,
    RetentionPolicy,
)


class KernelCleanupModule(BaseModule):
    """Ansible module adapter for kernel retention cleanup."""

    ARGUMENT_SPEC = {
        'latest_only': {'type': 'bool', 'default': False},
        'keep_last': {'type': 'int', 'default': 2},
        'boot_dir': {'type': 'path', 'default': '/boot'},
    }

    def execute(self):
        params = self.module.params
        policy = RetentionPolicy(
            latest_only=params['latest_only'],
            keep_last=params['keep_last'],
        )
        inventory = DebianKernelInventoryReader(
            self.module,
            boot_dir=params['boot_dir'],
        )
        purger = AptPackagePurger(AnsibleCommandRunner(self.module))
        service = KernelCleanupService(
            policy=policy,
            inventory=inventory,
            purger=purger,
        )
        plan = service.execute(check_mode=self.module.check_mode)
        return plan.to_result_dict()


# Backward-compatible alias for direct imports.
KernelCleanup = KernelCleanupModule


def main():
    module = AnsibleModule(
        argument_spec=KernelCleanupModule.ARGUMENT_SPEC,
        supports_check_mode=True,
    )
    module.run_command_environ_update = dict(C_LOCALE_ENV)
    KernelCleanupModule(module).run()


if __name__ == '__main__':
    main()

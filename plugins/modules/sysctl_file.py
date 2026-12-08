#!/usr/bin/python
# -*- coding: utf-8 -*-

#  Copyright (c) 2026 Alexander Ursu <alexander.ursu@gmail.com>
#  MIT License (see LICENSE file or https://opensource.org/licenses/MIT)
#  SPDX-License-Identifier: MIT

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

DOCUMENTATION = r"""
module: sysctl_file

short_description: Own one file in /etc/sysctl.d and hold the running kernel to it

version_added: "1.1.0"

description:
  - Writes one file in C(/etc/sysctl.d) whole, from O(reason) and O(settings), as
    C(root:root 0644). Whatever else the file held is replaced.
  - Reads the running value of every parameter from C(/proc/sys) and writes there only the
    parameters that differ from O(settings), whether or not the file changed. A changed comment
    alone touches nothing in the kernel.
  - After writing a parameter, reads it back and fails if the kernel holds another value (the
    kernel may refuse or clamp it).
  - An unknown parameter fails before anything is written.
  - O(state=absent) removes the file; the running values stay until the next boot.

options:
  name:
    description:
      - File name in C(/etc/sysctl.d), such as C(60-inotify.conf). A plain name ending in
        C(.conf), no directory.
    type: str
    required: true
  reason:
    description:
      - Why these values; written into the file as a comment, wrapped at 76 characters.
    type: str
    default: ''
  settings:
    description:
      - Parameter name in dotted form to value. A value is a string or an integer; several
        numbers go in one string separated by spaces (V(32768 60999)).
      - Required with O(state=present).
    type: dict
  state:
    description:
      - V(present) writes the file and holds the kernel to it; V(absent) removes the file.
    type: str
    choices: [present, absent]
    default: present

notes:
  - Supports check mode and diff mode; the diff shows the file and the running values that
    would change.
  - Parameter names whose components contain a dot (a VLAN interface such as C(eth0.10)) are
    not supported.

author:
  - Alexander Ursu (@aursu)
"""

EXAMPLES = r"""
- name: Enough inotify instances for kind
  aursu.baseprofile.sysctl_file:
    name: 60-inotify-kind.conf
    reason: containerd in a kind node runs out of inotify instances at 128.
    settings:
      fs.inotify.max_user_instances: 512
      fs.inotify.max_user_watches: 253727
"""

RETURN = r"""
path:
  description: The file's path.
  returned: always
  type: str
  sample: /etc/sysctl.d/60-inotify-kind.conf
file_changed:
  description: Whether the file was (or, in check mode, would be) written or removed.
  returned: always
  type: bool
changed_keys:
  description: Parameters whose running value was (or would be) written.
  returned: always
  type: list
  elements: str
  sample: [fs.inotify.max_user_instances]
"""

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.aursu.baseprofile.plugins.module_utils.base import BaseModule
from ansible_collections.aursu.baseprofile.plugins.module_utils.sysctl_file import (
    AnsibleSysctlFileStore,
    DEFAULT_CONF_DIR,
    DEFAULT_PROC_DIR,
    FileSystemProcSysClient,
    HEADER,
    SysctlFileManager,
    SysctlFileRenderer,
    SysctlSpec,
    SysctlValidator,
)


class SysctlFileModule(BaseModule):
    """Ansible module adapter owning one sysctl.d file and reconciling /proc/sys."""

    ARGUMENT_SPEC = {
        'name': {'type': 'str', 'required': True},
        'reason': {'type': 'str', 'default': ''},
        'settings': {'type': 'dict'},
        'state': {'type': 'str', 'choices': ['present', 'absent'], 'default': 'present'},
    }
    REQUIRED_IF = [('state', 'present', ['settings'])]

    def __init__(self, module, conf_dir=DEFAULT_CONF_DIR, proc_dir=DEFAULT_PROC_DIR):
        super(SysctlFileModule, self).__init__(module)
        self._conf_dir = conf_dir
        self._proc_dir = proc_dir

    def execute(self):
        params = self.module.params
        spec = SysctlSpec.from_params(
            name=params['name'],
            state=params['state'],
            reason=params['reason'],
            settings=params.get('settings'),
        )
        file_store = AnsibleSysctlFileStore(self.module, conf_dir=self._conf_dir)
        proc_client = FileSystemProcSysClient(proc_dir=self._proc_dir)
        manager = SysctlFileManager(
            file_store=file_store,
            proc_client=proc_client,
            renderer=SysctlFileRenderer(),
        )
        result = manager.apply(spec, check_mode=self.module.check_mode)
        return result.to_result_dict()


# Backward-compatible aliases for direct imports.
SysctlFile = SysctlFileModule
normalised = SysctlValidator.normalize_value


def main():
    module = AnsibleModule(
        argument_spec=SysctlFileModule.ARGUMENT_SPEC,
        required_if=SysctlFileModule.REQUIRED_IF,
        supports_check_mode=True,
    )
    SysctlFileModule(module).run()


if __name__ == '__main__':
    main()

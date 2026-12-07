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

import os
import re
import tempfile
import textwrap

from ansible.module_utils.basic import AnsibleModule

HEADER = '# Managed by Ansible (aursu.baseprofile.sysctl_file); local edits are overwritten.'
KEY = re.compile(r'^[A-Za-z0-9_]+(\.[A-Za-z0-9_-]+)+$')
NAME = re.compile(r'^[A-Za-z0-9_.-]+\.conf$')


def normalised(value):
    """A running or wanted value as one comparable string: /proc/sys separates numbers by tabs."""
    return ' '.join(str(value).split())


class SysctlFile:
    """One file in sysctl.d, written whole, and the running kernel held to it."""

    def __init__(self, module, conf_dir='/etc/sysctl.d', proc_dir='/proc/sys'):
        self.module = module
        self.proc_dir = proc_dir
        params = module.params
        if not NAME.match(params['name']):
            module.fail_json(msg="name must be a plain file name ending in .conf, got %r" % params['name'])
        self.path = os.path.join(conf_dir, params['name'])
        self.reason = params['reason']
        self.settings = self.validated(params['settings']) if params['state'] == 'present' else {}

    def validated(self, settings):
        if not settings:
            self.module.fail_json(msg='settings must be a non-empty map with state=present')
        for key, value in settings.items():
            if not KEY.match(key):
                self.module.fail_json(msg='%r is not a parameter name in dotted form' % key)
            if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
                self.module.fail_json(msg='%s: the value must be a string or an integer, got %r' % (key, value))
        return {key: normalised(value) for key, value in settings.items()}

    def render(self):
        comment = ['# ' + line for line in textwrap.wrap(self.reason, 76)]
        body = ['%s = %s' % (key, value) for key, value in self.settings.items()]
        return '\n'.join([HEADER] + comment + body) + '\n'

    def proc_path(self, key):
        return os.path.join(self.proc_dir, *key.split('.'))

    def running(self, key):
        try:
            with open(self.proc_path(key)) as handle:
                return normalised(handle.read())
        except (IOError, OSError) as error:
            self.module.fail_json(msg='%s: cannot read the running value: %s' % (key, error))

    def current_file(self):
        if not os.path.exists(self.path):
            return None
        with open(self.path) as handle:
            return handle.read()

    def write_file(self, content):
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path), prefix='.sysctl_file.')
        with os.fdopen(fd, 'w') as handle:
            handle.write(content)
        os.chmod(tmp, 0o644)
        self.module.atomic_move(tmp, self.path)

    def set_running(self, key, value):
        try:
            with open(self.proc_path(key), 'w') as handle:
                handle.write(value)
        except (IOError, OSError) as error:
            self.module.fail_json(msg='%s: the kernel refused %r: %s' % (key, value, error))
        held = self.running(key)
        if held != value:
            self.module.fail_json(msg='%s: wrote %r, the kernel holds %r' % (key, value, held))

    def run(self):
        before = self.current_file()
        after = self.render() if self.settings else None
        running = {key: self.running(key) for key in self.settings}
        drift = [key for key, value in self.settings.items() if running[key] != value]
        file_changed = before != after
        if not self.module.check_mode:
            if file_changed and after is None:
                os.remove(self.path)
            elif file_changed:
                self.write_file(after)
            for key in drift:
                self.set_running(key, self.settings[key])
        # Ownership and mode of the file on disk; in a dry run that would create it, none yet.
        if after is not None and os.path.exists(self.path):
            file_args = self.module.load_file_common_arguments(
                dict(path=self.path, owner='root', group='root', mode='0644'))
            file_changed = self.module.set_fs_attributes_if_different(file_args, file_changed)
        diff = [dict(before_header=self.path, after_header=self.path,
                     before=before or '', after=after or '')]
        if drift:
            diff.append(dict(before_header='running kernel', after_header='running kernel',
                             before=''.join('%s = %s\n' % (k, running[k]) for k in drift),
                             after=''.join('%s = %s\n' % (k, self.settings[k]) for k in drift)))
        self.module.exit_json(changed=file_changed or bool(drift), path=self.path,
                              file_changed=file_changed, changed_keys=drift, diff=diff)


def main():
    module = AnsibleModule(
        argument_spec=dict(
            name=dict(type='str', required=True),
            reason=dict(type='str', default=''),
            settings=dict(type='dict'),
            state=dict(type='str', choices=['present', 'absent'], default='present'),
        ),
        required_if=[('state', 'present', ['settings'])],
        supports_check_mode=True,
    )
    SysctlFile(module).run()


if __name__ == '__main__':
    main()

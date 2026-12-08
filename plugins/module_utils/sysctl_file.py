# -*- coding: utf-8 -*-
# Copyright (c) 2026 Alexander Ursu <alexander.ursu@gmail.com>
# MIT License (see LICENSE file or https://opensource.org/licenses/MIT)
# SPDX-License-Identifier: MIT
"""OOP domain model for owning a /etc/sysctl.d file and reconciling /proc/sys."""

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
import os
import re
import tempfile
import textwrap
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ansible_collections.aursu.baseprofile.plugins.module_utils.base import (
    StateApplyError,
    StateReadError,
    ValidationError,
    VerificationError,
)

HEADER = '# Managed by Ansible (aursu.baseprofile.sysctl_file); local edits are overwritten.'
DEFAULT_CONF_DIR = '/etc/sysctl.d'
DEFAULT_PROC_DIR = '/proc/sys'
DEFAULT_OWNER = 'root'
DEFAULT_GROUP = 'root'
DEFAULT_MODE_STR = '0644'
DEFAULT_MODE_INT = 0o644
COMMENT_WRAP_WIDTH = 76

# \Z instead of $ so trailing newlines never pass validation.
KEY_PATTERN = re.compile(r'^[A-Za-z0-9_]+(\.[A-Za-z0-9_-]+)+\Z')
NAME_PATTERN = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.-]*\.conf\Z')


class SysctlState(str, Enum):
    """Desired lifecycle state of a sysctl.d configuration file."""

    PRESENT = 'present'
    ABSENT = 'absent'

    @classmethod
    def parse(cls, value):
        # type: (Any) -> SysctlState
        try:
            return cls(value)
        except ValueError:
            choices = ', '.join(item.value for item in cls)
            raise ValidationError('state must be one of (%s), got %r' % (choices, value))


class SysctlValidator:
    """Validates and normalizes sysctl file names, keys, and values."""

    @staticmethod
    def normalize_value(value):
        # type: (Any) -> str
        """Normalize a running or desired value to single-space-separated tokens."""
        return ' '.join(str(value).split())

    @classmethod
    def validate_name(cls, name):
        # type: (Any) -> str
        if (
            not isinstance(name, str)
            or not NAME_PATTERN.match(name)
            or '..' in name
            or os.path.basename(name) != name
        ):
            raise ValidationError(
                'name must be a plain file name ending in .conf, got %r' % (name,)
            )
        return name

    @classmethod
    def validate_key(cls, key):
        # type: (Any) -> str
        if not isinstance(key, str) or not KEY_PATTERN.match(key):
            raise ValidationError('%r is not a parameter name in dotted form' % (key,))
        return key

    @classmethod
    def validate_value(cls, key, value):
        # type: (str, Any) -> str
        if (
            isinstance(value, bool)
            or not isinstance(value, (str, int))
            or '\x00' in str(value)
            or not str(value).strip()
        ):
            raise ValidationError(
                '%s: the value must be a string or an integer, got %r' % (key, value)
            )
        return cls.normalize_value(value)

    @classmethod
    def validate_settings(cls, settings):
        # type: (Any) -> Tuple[Tuple[str, str], ...]
        if not isinstance(settings, Mapping) or not settings:
            raise ValidationError('settings must be a non-empty map with state=present')
        normalized = []
        for key, value in settings.items():
            valid_key = cls.validate_key(key)
            valid_value = cls.validate_value(valid_key, value)
            normalized.append((valid_key, valid_value))
        return tuple(normalized)


@dataclass(frozen=True)
class SysctlSpec:
    """Validated, immutable specification for one /etc/sysctl.d file."""

    name: str
    state: SysctlState
    reason: str = ''
    settings: Tuple[Tuple[str, str], ...] = ()

    @property
    def is_present(self):
        # type: () -> bool
        return self.state is SysctlState.PRESENT

    @property
    def settings_map(self):
        # type: () -> Dict[str, str]
        return dict(self.settings)

    @classmethod
    def from_params(cls, name, state='present', reason='', settings=None):
        # type: (Any, Any, Any, Any) -> SysctlSpec
        valid_name = SysctlValidator.validate_name(name)
        parsed_state = SysctlState.parse(state)
        if reason is None:
            reason_text = ''
        elif isinstance(reason, str):
            reason_text = reason
        else:
            raise ValidationError('reason must be a string, got %r' % (reason,))

        if parsed_state is SysctlState.PRESENT:
            valid_settings = SysctlValidator.validate_settings(settings)
        else:
            valid_settings = ()

        return cls(
            name=valid_name,
            state=parsed_state,
            reason=reason_text,
            settings=valid_settings,
        )


class SysctlFileRenderer:
    """Renders a SysctlSpec into the canonical sysctl.d file contents."""

    def __init__(self, header=HEADER, wrap_width=COMMENT_WRAP_WIDTH):
        # type: (str, int) -> None
        self._header = header
        self._wrap_width = wrap_width

    def _render_reason(self, reason):
        # type: (str) -> List[str]
        return ['# ' + line for line in textwrap.wrap(reason, self._wrap_width)]

    def render(self, spec):
        # type: (SysctlSpec) -> Optional[str]
        if not spec.is_present:
            return None
        comments = self._render_reason(spec.reason)
        body = ['%s = %s' % (key, value) for key, value in spec.settings]
        return '\n'.join([self._header] + comments + body) + '\n'


class ProcSysClient(ABC):
    """Abstract client for reading and reconciling live kernel parameters."""

    @abstractmethod
    def read(self, key):
        # type: (str) -> str
        """Read and normalize the live value of a parameter."""

    @abstractmethod
    def write(self, key, value):
        # type: (str, str) -> None
        """Write a desired parameter value to the running kernel."""

    def apply_and_verify(self, key, value):
        # type: (str, str) -> None
        """Write a value and verify the kernel holds it unchanged."""
        self.write(key, value)
        held = self.read(key)
        if held != value:
            raise VerificationError(
                '%s: wrote %r, the kernel holds %r' % (key, value, held)
            )


class FileSystemProcSysClient(ProcSysClient):
    """ProcSysClient operating directly on /proc/sys."""

    def __init__(self, proc_dir=DEFAULT_PROC_DIR):
        # type: (str) -> None
        self._proc_dir = proc_dir

    def proc_path(self, key):
        # type: (str) -> str
        return os.path.join(self._proc_dir, *key.split('.'))

    def read(self, key):
        # type: (str) -> str
        try:
            with open(self.proc_path(key), 'r', encoding='utf-8') as handle:
                return SysctlValidator.normalize_value(handle.read())
        except (IOError, OSError) as error:
            raise StateReadError('%s: cannot read the running value: %s' % (key, error))

    def write(self, key, value):
        # type: (str, str) -> None
        try:
            with open(self.proc_path(key), 'w', encoding='utf-8') as handle:
                handle.write(value)
        except (IOError, OSError) as error:
            raise StateApplyError('%s: the kernel refused %r: %s' % (key, value, error))


class SysctlFileStore(ABC):
    """Abstract storage for files under /etc/sysctl.d."""

    @abstractmethod
    def path_for(self, name):
        # type: (str) -> str
        """Return the absolute path for a validated config file name."""

    @abstractmethod
    def exists(self, path):
        # type: (str) -> bool
        """Return whether the target file currently exists on disk."""

    @abstractmethod
    def read(self, path):
        # type: (str) -> Optional[str]
        """Return current file text, or None if the file does not exist."""

    @abstractmethod
    def write_atomic(self, path, content):
        # type: (str, str) -> None
        """Atomically write file contents with canonical permissions."""

    @abstractmethod
    def remove(self, path):
        # type: (str) -> None
        """Remove an existing sysctl configuration file."""

    @abstractmethod
    def ensure_attributes(self, path, changed):
        # type: (str, bool) -> bool
        """Ensure owner/group/mode on an existing file; return updated changed flag."""


class AnsibleSysctlFileStore(SysctlFileStore):
    """FileStore using AnsibleModule atomic moves and filesystem attribute helpers."""

    def __init__(
        self,
        module,
        conf_dir=DEFAULT_CONF_DIR,
        owner=DEFAULT_OWNER,
        group=DEFAULT_GROUP,
        mode=DEFAULT_MODE_STR,
        file_mode=DEFAULT_MODE_INT,
    ):
        # type: (Any, str, str, str, str, int) -> None
        self._module = module
        self._conf_dir = conf_dir
        self._owner = owner
        self._group = group
        self._mode = mode
        self._file_mode = file_mode

    def path_for(self, name):
        # type: (str) -> str
        return os.path.join(self._conf_dir, name)

    def exists(self, path):
        # type: (str) -> bool
        return os.path.exists(path)

    def read(self, path):
        # type: (str) -> Optional[str]
        if not self.exists(path):
            return None
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                return handle.read()
        except (IOError, OSError) as error:
            raise StateReadError('%s: cannot read file: %s' % (path, error))

    def write_atomic(self, path, content):
        # type: (str, str) -> None
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=os.path.dirname(path),
                prefix='.sysctl_file.',
            )
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(content)
            os.chmod(tmp_path, self._file_mode)
            self._module.atomic_move(tmp_path, path)
            tmp_path = None
        except (IOError, OSError) as error:
            raise StateApplyError('%s: cannot write file: %s' % (path, error))
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def remove(self, path):
        # type: (str) -> None
        try:
            os.remove(path)
        except (IOError, OSError) as error:
            raise StateApplyError('%s: cannot remove file: %s' % (path, error))

    def ensure_attributes(self, path, changed):
        # type: (str, bool) -> bool
        file_args = self._module.load_file_common_arguments({
            'path': path,
            'owner': self._owner,
            'group': self._group,
            'mode': self._mode,
        })
        return bool(self._module.set_fs_attributes_if_different(file_args, changed))


@dataclass(frozen=True)
class SysctlApplyResult:
    """Immutable outcome and diff payload of applying a SysctlSpec."""

    path: str
    file_changed: bool
    changed_keys: Tuple[str, ...]
    before_content: Optional[str]
    after_content: Optional[str]
    running_before: Tuple[Tuple[str, str], ...]
    desired_settings: Tuple[Tuple[str, str], ...]

    @property
    def changed(self):
        # type: () -> bool
        return self.file_changed or bool(self.changed_keys)

    def build_diff(self):
        # type: () -> List[Dict[str, str]]
        diff = [{
            'before_header': self.path,
            'after_header': self.path,
            'before': self.before_content or '',
            'after': self.after_content or '',
        }]
        if self.changed_keys:
            running_map = dict(self.running_before)
            desired_map = dict(self.desired_settings)
            diff.append({
                'before_header': 'running kernel',
                'after_header': 'running kernel',
                'before': ''.join('%s = %s\n' % (k, running_map[k]) for k in self.changed_keys),
                'after': ''.join('%s = %s\n' % (k, desired_map[k]) for k in self.changed_keys),
            })
        return diff

    def to_result_dict(self):
        # type: () -> Dict[str, Any]
        return {
            'changed': self.changed,
            'path': self.path,
            'file_changed': self.file_changed,
            'changed_keys': list(self.changed_keys),
            'diff': self.build_diff(),
        }


class SysctlFileManager:
    """Reconciles a /etc/sysctl.d file and the running kernel against a SysctlSpec."""

    def __init__(self, file_store, proc_client, renderer=None):
        # type: (SysctlFileStore, ProcSysClient, Optional[SysctlFileRenderer]) -> None
        self._file_store = file_store
        self._proc_client = proc_client
        self._renderer = renderer or SysctlFileRenderer()

    def apply(self, spec, check_mode=False):
        # type: (SysctlSpec, bool) -> SysctlApplyResult
        path = self._file_store.path_for(spec.name)
        before = self._file_store.read(path)
        after = self._renderer.render(spec)

        # Read every running value before mutating anything so an unknown key fails early.
        running_pairs = tuple((key, self._proc_client.read(key)) for key, _ in spec.settings)
        running_map = dict(running_pairs)
        drift = tuple(
            key for key, value in spec.settings
            if running_map[key] != value
        )
        file_changed = before != after

        if not check_mode:
            if file_changed and after is None:
                self._file_store.remove(path)
            elif file_changed:
                self._file_store.write_atomic(path, after)
            desired_map = spec.settings_map
            for key in drift:
                self._proc_client.apply_and_verify(key, desired_map[key])

        # Enforce ownership and mode when the file exists on disk; in check mode on a new
        # file nothing exists yet, matching Ansible's standard check-mode semantics.
        if after is not None and self._file_store.exists(path):
            file_changed = self._file_store.ensure_attributes(path, file_changed)

        return SysctlApplyResult(
            path=path,
            file_changed=file_changed,
            changed_keys=drift,
            before_content=before,
            after_content=after,
            running_before=running_pairs,
            desired_settings=spec.settings,
        )

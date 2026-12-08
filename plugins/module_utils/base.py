# -*- coding: utf-8 -*-
# Copyright (c) 2026 Alexander Ursu <alexander.ursu@gmail.com>
# MIT License (see LICENSE file or https://opensource.org/licenses/MIT)
# SPDX-License-Identifier: MIT
"""Shared OOP abstractions, exceptions, and runners for aursu.baseprofile."""

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence

C_LOCALE_ENV = {
    'LANG': 'C',
    'LC_ALL': 'C',
    'LC_MESSAGES': 'C',
    'LC_CTYPE': 'C',
}


class BaseprofileError(Exception):
    """Domain error translated to an Ansible module failure at the boundary."""

    def __init__(self, msg, **details):
        # type: (str, **Any) -> None
        super(BaseprofileError, self).__init__(msg)
        self.msg = msg
        self.details = details


class ValidationError(BaseprofileError, ValueError):
    """Raised when module input or policy parameters fail validation."""


class StateReadError(BaseprofileError):
    """Raised when current host state cannot be inspected."""


class StateApplyError(BaseprofileError):
    """Raised when applying desired host state fails."""


class VerificationError(BaseprofileError):
    """Raised when post-apply verification finds unexpected host state."""


@dataclass(frozen=True)
class CommandResult:
    """Immutable outcome of executing an external command."""

    rc: int
    stdout: str
    stderr: str

    @property
    def succeeded(self):
        # type: () -> bool
        return self.rc == 0


class CommandRunner(ABC):
    """Abstract interface for locating and executing system commands."""

    @abstractmethod
    def find_executable(self, name, required=True):
        # type: (str, bool) -> Optional[str]
        """Resolve an executable on PATH."""

    @abstractmethod
    def run(self, command, environ_update=None):
        # type: (Sequence[str], Optional[Mapping[str, str]]) -> CommandResult
        """Execute a command vector and return its structured result."""


class AnsibleCommandRunner(CommandRunner):
    """CommandRunner backed by an AnsibleModule instance."""

    def __init__(self, module):
        # type: (Any) -> None
        self._module = module

    def find_executable(self, name, required=True):
        # type: (str, bool) -> Optional[str]
        return self._module.get_bin_path(name, required=required)

    def run(self, command, environ_update=None):
        # type: (Sequence[str], Optional[Mapping[str, str]]) -> CommandResult
        kwargs = {}
        if environ_update is not None:
            kwargs['environ_update'] = dict(environ_update)
        rc, out, err = self._module.run_command(list(command), **kwargs)
        return CommandResult(rc=rc, stdout=out, stderr=err)


class BaseModule(ABC):
    """Template-method base class for state-changing Ansible modules.

    Subclasses implement ``execute()`` and raise ``BaseprofileError`` on
    recoverable domain failures; ``run()`` maps the outcome to ``exit_json``
    or ``fail_json`` at the Ansible boundary.
    """

    def __init__(self, module):
        # type: (Any) -> None
        self.module = module

    @abstractmethod
    def execute(self):
        # type: () -> Dict[str, Any]
        """Run module logic and return the result payload for exit_json."""

    def run(self):
        # type: () -> None
        try:
            result = self.execute()
        except BaseprofileError as error:
            self.module.fail_json(msg=error.msg, **error.details)
            return
        self.module.exit_json(**result)

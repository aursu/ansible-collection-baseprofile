#!/usr/bin/python
# -*- coding: utf-8 -*-
# pyright: reportMissingImports=false
# pylint: disable=import-error

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

import unittest
from unittest.mock import MagicMock

from ansible_collections.aursu.baseprofile.plugins.module_utils.base import (
    AnsibleCommandRunner,
    BaseModule,
    BaseprofileError,
    C_LOCALE_ENV,
    CommandResult,
    StateApplyError,
    StateReadError,
    ValidationError,
    VerificationError,
)


class _DummyModule(BaseModule):
    """Concrete BaseModule test double."""

    def __init__(self, module, outcome=None, error=None):
        super(_DummyModule, self).__init__(module)
        self._outcome = outcome or {}
        self._error = error

    def execute(self):
        if self._error is not None:
            raise self._error
        return self._outcome


class TestExceptions(unittest.TestCase):

    def test_baseprofile_error_stores_msg_and_details(self):
        err = BaseprofileError('something failed', rc=1, path='/tmp/x')
        self.assertEqual(err.msg, 'something failed')
        self.assertEqual(str(err), 'something failed')
        self.assertEqual(err.details, {'rc': 1, 'path': '/tmp/x'})

    def test_validation_error_is_both_baseprofile_and_value_error(self):
        err = ValidationError('bad input')
        self.assertIsInstance(err, BaseprofileError)
        self.assertIsInstance(err, ValueError)

    def test_subclasses_inherit_from_baseprofile_error(self):
        for cls in (ValidationError, StateReadError, StateApplyError, VerificationError):
            self.assertTrue(issubclass(cls, BaseprofileError))


class TestCommandResult(unittest.TestCase):

    def test_succeeded_true_on_zero_rc(self):
        result = CommandResult(rc=0, stdout='ok', stderr='')
        self.assertTrue(result.succeeded)

    def test_succeeded_false_on_nonzero_rc(self):
        result = CommandResult(rc=100, stdout='', stderr='err')
        self.assertFalse(result.succeeded)

    def test_is_immutable(self):
        result = CommandResult(rc=0, stdout='', stderr='')
        with self.assertRaises(Exception):
            result.rc = 1


class TestAnsibleCommandRunner(unittest.TestCase):

    def test_find_executable_delegates_to_module(self):
        module = MagicMock()
        module.get_bin_path.return_value = '/usr/bin/apt-get'
        runner = AnsibleCommandRunner(module)

        path = runner.find_executable('apt-get', required=True)

        self.assertEqual(path, '/usr/bin/apt-get')
        module.get_bin_path.assert_called_once_with('apt-get', required=True)

    def test_run_without_environ_update(self):
        module = MagicMock()
        module.run_command.return_value = (0, 'out', 'err')
        runner = AnsibleCommandRunner(module)

        result = runner.run(('echo', 'hello'))

        self.assertEqual(result, CommandResult(rc=0, stdout='out', stderr='err'))
        module.run_command.assert_called_once_with(['echo', 'hello'])

    def test_run_with_environ_update_copies_mapping(self):
        module = MagicMock()
        module.run_command.return_value = (2, '', 'boom')
        runner = AnsibleCommandRunner(module)

        result = runner.run(['apt-get', 'purge'], environ_update={'DEBIAN_FRONTEND': 'noninteractive'})

        self.assertFalse(result.succeeded)
        self.assertEqual(result.rc, 2)
        module.run_command.assert_called_once_with(
            ['apt-get', 'purge'],
            environ_update={'DEBIAN_FRONTEND': 'noninteractive'},
        )


class TestBaseModule(unittest.TestCase):

    def test_run_calls_exit_json_on_success(self):
        module = MagicMock()
        _DummyModule(module, outcome={'changed': True, 'count': 2}).run()

        module.exit_json.assert_called_once_with(changed=True, count=2)
        module.fail_json.assert_not_called()

    def test_run_calls_fail_json_with_details_on_domain_error(self):
        module = MagicMock()
        error = StateApplyError('purge failed', rc=100, stderr='no space')
        _DummyModule(module, error=error).run()

        module.fail_json.assert_called_once_with(msg='purge failed', rc=100, stderr='no space')
        module.exit_json.assert_not_called()

    def test_run_does_not_swallow_unexpected_exceptions(self):
        module = MagicMock()
        with self.assertRaises(RuntimeError):
            _DummyModule(module, error=RuntimeError('bug')).run()
        module.fail_json.assert_not_called()
        module.exit_json.assert_not_called()

    def test_c_locale_env_sets_all_locale_vars(self):
        self.assertEqual(
            C_LOCALE_ENV,
            {'LANG': 'C', 'LC_ALL': 'C', 'LC_MESSAGES': 'C', 'LC_CTYPE': 'C'},
        )


if __name__ == '__main__':
    unittest.main()

#!/usr/bin/python
# -*- coding: utf-8 -*-

from __future__ import (absolute_import, division, print_function)
__metaclass__ = type

import importlib.util
import io
import os
import shutil
import tempfile
import unittest
import urllib.error


def _load_preflight_module():
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
    script_path = os.path.join(repo_root, '.github', 'scripts', 'release_preflight.py')
    spec = importlib.util.spec_from_file_location('release_preflight', script_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


preflight = _load_preflight_module()


class _FakeHttpResponse:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TestReporter(unittest.TestCase):

    def test_plain_mode_prefixes_warnings_and_errors(self):
        out, err = io.StringIO(), io.StringIO()
        reporter = preflight.Reporter(github_actions=False, stdout=out, stderr=err)
        reporter.info('hello')
        reporter.warn('careful')
        reporter.error('boom')

        self.assertEqual(out.getvalue(), 'hello\n')
        self.assertEqual(err.getvalue(), 'WARNING: careful\nERROR: boom\n')

    def test_github_actions_mode_emits_annotations(self):
        out, err = io.StringIO(), io.StringIO()
        reporter = preflight.Reporter(github_actions=True, stdout=out, stderr=err)
        reporter.info('hello')
        reporter.warn('careful')
        reporter.error('boom')

        self.assertEqual(out.getvalue(), 'hello\n')
        self.assertEqual(err.getvalue(), '::warning::careful\n::error::boom\n')


class TestGalaxyMetadata(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def _write(self, content):
        path = os.path.join(self.tmpdir, 'galaxy.yml')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(content)
        return path

    def test_loads_valid_metadata(self):
        path = self._write('namespace: aursu\nname: baseprofile\nversion: "1.2.0"\n')
        meta = preflight.GalaxyMetadata.from_file(path)
        self.assertEqual(meta.namespace, 'aursu')
        self.assertEqual(meta.name, 'baseprofile')
        self.assertEqual(meta.version, '1.2.0')
        self.assertEqual(meta.fqcn, 'aursu.baseprofile')

    def test_missing_file_raises_cannot_run(self):
        with self.assertRaises(preflight.PreflightCannotRunError):
            preflight.GalaxyMetadata.from_file(os.path.join(self.tmpdir, 'missing.yml'))

    def test_malformed_yaml_raises_cannot_run(self):
        path = self._write('namespace: [unterminated\n')
        with self.assertRaises(preflight.PreflightCannotRunError):
            preflight.GalaxyMetadata.from_file(path)

    def test_non_mapping_yaml_raises_cannot_run(self):
        path = self._write('- item1\n- item2\n')
        with self.assertRaises(preflight.PreflightCannotRunError):
            preflight.GalaxyMetadata.from_file(path)

    def test_missing_keys_raises_cannot_run(self):
        path = self._write('namespace: aursu\n')
        with self.assertRaises(preflight.PreflightCannotRunError) as ctx:
            preflight.GalaxyMetadata.from_file(path)
        self.assertIn('name', str(ctx.exception))
        self.assertIn('version', str(ctx.exception))

    def test_float_version_raises_cannot_run(self):
        path = self._write('namespace: aursu\nname: baseprofile\nversion: 1.2\n')
        with self.assertRaises(preflight.PreflightCannotRunError) as ctx:
            preflight.GalaxyMetadata.from_file(path)
        self.assertIn('float', str(ctx.exception))


class TestChecks(unittest.TestCase):

    def setUp(self):
        self.out = io.StringIO()
        self.err = io.StringIO()
        self.reporter = preflight.Reporter(github_actions=False, stdout=self.out, stderr=self.err)
        self.meta = preflight.GalaxyMetadata('aursu', 'baseprofile', '1.2.0')

    def test_semver_check_accepts_valid_and_rejects_invalid(self):
        self.assertTrue(preflight.SemverCheck().run(self.meta, self.reporter))
        bad = preflight.GalaxyMetadata('aursu', 'baseprofile', 'not-a-version')
        self.assertFalse(preflight.SemverCheck().run(bad, self.reporter))
        empty = preflight.GalaxyMetadata('aursu', 'baseprofile', '')
        self.assertFalse(preflight.SemverCheck().run(empty, self.reporter))

    def test_tag_match_check(self):
        self.assertTrue(preflight.TagMatchCheck('v1.2.0').run(self.meta, self.reporter))
        self.assertTrue(preflight.TagMatchCheck('1.2.0').run(self.meta, self.reporter))
        self.assertTrue(preflight.TagMatchCheck(None).run(self.meta, self.reporter))
        self.assertFalse(preflight.TagMatchCheck('v1.1.0').run(self.meta, self.reporter))

    def test_not_published_check_handles_404_200_500_and_network_error(self):
        def opener_404(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, None)

        def opener_200(req, timeout):
            return _FakeHttpResponse(200)

        def opener_500(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 500, 'Server Error', {}, None)

        def opener_down(req, timeout):
            raise urllib.error.URLError('offline')

        self.assertTrue(
            preflight.NotPublishedCheck(preflight.GalaxyApiClient(opener=opener_404))
            .run(self.meta, self.reporter)
        )
        self.assertFalse(
            preflight.NotPublishedCheck(preflight.GalaxyApiClient(opener=opener_200))
            .run(self.meta, self.reporter)
        )
        self.assertTrue(
            preflight.NotPublishedCheck(preflight.GalaxyApiClient(opener=opener_500))
            .run(self.meta, self.reporter)
        )
        self.assertTrue(
            preflight.NotPublishedCheck(preflight.GalaxyApiClient(opener=opener_down))
            .run(self.meta, self.reporter)
        )


class TestReleasePreflightCLI(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.galaxy_yml = os.path.join(self.tmpdir, 'galaxy.yml')
        with open(self.galaxy_yml, 'w', encoding='utf-8') as handle:
            handle.write('namespace: aursu\nname: baseprofile\nversion: 1.2.0\n')

    def tearDown(self):
        shutil.rmtree(self.tmpdir)

    def test_cli_returns_ok_with_skip_galaxy(self):
        out, err = io.StringIO(), io.StringIO()
        cli = preflight.ReleasePreflightCLI(
            reporter=preflight.Reporter(github_actions=False, stdout=out, stderr=err)
        )
        rc = cli.run(['--galaxy-yml', self.galaxy_yml, '--tag', 'v1.2.0', '--skip-galaxy'])
        self.assertEqual(rc, preflight.EXIT_OK)
        self.assertIn('safe to publish', out.getvalue())

    def test_cli_returns_refused_on_tag_mismatch_and_still_checks_galaxy(self):
        out, err = io.StringIO(), io.StringIO()
        client = preflight.GalaxyApiClient(opener=lambda req, timeout: _FakeHttpResponse(200))
        cli = preflight.ReleasePreflightCLI(
            reporter=preflight.Reporter(github_actions=False, stdout=out, stderr=err),
            client=client,
        )
        rc = cli.run(['--galaxy-yml', self.galaxy_yml, '--tag', 'v9.9.9'])
        self.assertEqual(rc, preflight.EXIT_REFUSED)
        self.assertIn('does not match', err.getvalue())
        self.assertIn('already published', err.getvalue())

    def test_cli_returns_cannot_run_on_missing_file(self):
        out, err = io.StringIO(), io.StringIO()
        cli = preflight.ReleasePreflightCLI(
            reporter=preflight.Reporter(github_actions=False, stdout=out, stderr=err)
        )
        rc = cli.run(['--galaxy-yml', os.path.join(self.tmpdir, 'nope.yml'), '--skip-galaxy'])
        self.assertEqual(rc, preflight.EXIT_CANNOT_RUN)


if __name__ == '__main__':
    unittest.main()

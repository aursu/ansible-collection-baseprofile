#!/usr/bin/env python3
"""Pre-flight guards for publishing an Ansible collection to Galaxy.

Two properties of Galaxy make a bad publish permanent rather than merely annoying:
it takes the version from ``galaxy.yml`` and ignores the git tag entirely, and it
refuses a version it already holds. So a tag that does not match ``galaxy.yml``
publishes the wrong version under the right name, and the tag cannot be re-pointed
at a corrected artifact afterwards - only abandoned.

Both failures are cheap to detect before the build and impossible to repair after
the upload, which is the whole argument for checking here.

Run it in CI, and by hand before tagging::

    python .github/scripts/release_preflight.py --tag v1.7.0

Without ``--tag`` it falls back to ``GITHUB_REF_NAME``; with neither, the tag
check is skipped and only the version itself is checked.

Exit codes: ``0`` clean, ``1`` a guard refused the release, ``2`` the check could
not run (bad arguments, unreadable or malformed ``galaxy.yml``).
"""

from abc import ABC, abstractmethod
import argparse
from dataclasses import dataclass
from enum import IntEnum
import os
import sys
from typing import Callable, Optional, Sequence, TextIO
import urllib.error
import urllib.request

VERSION_URL = (
    "https://galaxy.ansible.com/api/v3/plugin/ansible/content/published"
    "/collections/index/{namespace}/{name}/versions/{version}/"
)


class ExitCode(IntEnum):
    """Structured process exit codes for release pre-flight checks."""

    OK = 0
    REFUSED = 1
    CANNOT_RUN = 2


EXIT_OK = int(ExitCode.OK)
EXIT_REFUSED = int(ExitCode.REFUSED)
EXIT_CANNOT_RUN = int(ExitCode.CANNOT_RUN)


class PreflightCannotRunError(Exception):
    """Raised when pre-flight cannot execute due to missing tools or bad input."""


class Reporter:
    """Formats messages as GitHub Actions annotations in CI or plain text locally."""

    def __init__(
        self,
        github_actions: Optional[bool] = None,
        stdout: Optional[TextIO] = None,
        stderr: Optional[TextIO] = None,
    ) -> None:
        self._github_actions = (
            os.environ.get("GITHUB_ACTIONS") == "true"
            if github_actions is None
            else github_actions
        )
        self._stdout = stdout or sys.stdout
        self._stderr = stderr or sys.stderr

    def _emit(self, level: str, message: str) -> None:
        stream = self._stdout if level == "notice" else self._stderr
        if self._github_actions and level in ("error", "warning"):
            stream.write("::%s::%s\n" % (level, message))
        else:
            prefix = {"error": "ERROR: ", "warning": "WARNING: "}.get(level, "")
            stream.write("%s%s\n" % (prefix, message))
        stream.flush()

    def error(self, message: str) -> None:
        self._emit("error", message)

    def warn(self, message: str) -> None:
        self._emit("warning", message)

    def info(self, message: str) -> None:
        self._emit("notice", message)


@dataclass(frozen=True)
class GalaxyMetadata:
    """Collection identity parsed from galaxy.yml."""

    namespace: str
    name: str
    version: str

    @property
    def fqcn(self) -> str:
        return "%s.%s" % (self.namespace, self.name)

    @classmethod
    def from_file(cls, path: str) -> "GalaxyMetadata":
        """Load and validate (namespace, name, version) from a galaxy.yml file."""
        try:
            import yaml
        except ImportError as exc:
            raise PreflightCannotRunError(
                "PyYAML is required: pip install ansible-core"
            ) from exc

        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = yaml.safe_load(handle)
        except (IOError, OSError) as exc:
            raise PreflightCannotRunError("Could not read %s: %s" % (path, exc)) from exc
        except yaml.YAMLError as exc:
            raise PreflightCannotRunError("%s is not valid YAML: %s" % (path, exc)) from exc

        if not isinstance(data, dict):
            raise PreflightCannotRunError("%s does not contain a mapping." % path)

        missing = [key for key in ("namespace", "name", "version") if not data.get(key)]
        if missing:
            raise PreflightCannotRunError(
                "%s is missing required key(s): %s" % (path, ", ".join(missing))
            )

        # A YAML scalar like 1.7 loads as a float and 1 as an int. Both are invalid
        # versions, and str() on them would quietly produce a plausible string.
        version = data["version"]
        if not isinstance(version, str):
            raise PreflightCannotRunError(
                'version in %s is %s (%r), not a string. Quote it: version: "%s".'
                % (path, type(version).__name__, version, version)
            )

        return cls(
            namespace=str(data["namespace"]),
            name=str(data["name"]),
            version=version,
        )


class GalaxyApiClient:
    """HTTP client querying Ansible Galaxy's collection version endpoint."""

    def __init__(
        self,
        url_template: str = VERSION_URL,
        opener: Optional[Callable[..., object]] = None,
    ) -> None:
        self._url_template = url_template
        self._opener = opener or urllib.request.urlopen

    def version_url(self, metadata: GalaxyMetadata) -> str:
        return self._url_template.format(
            namespace=metadata.namespace,
            name=metadata.name,
            version=metadata.version,
        )

    def fetch_status(
        self,
        metadata: GalaxyMetadata,
        timeout: float,
        reporter: Reporter,
    ) -> Optional[int]:
        """Return Galaxy's HTTP status for this exact version, or None if unreachable."""
        request = urllib.request.Request(self.version_url(metadata), method="GET")
        try:
            with self._opener(request, timeout=timeout) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            # 404 is the answer we want and arrives as an exception, not a result.
            return exc.code
        except (urllib.error.URLError, OSError) as exc:
            reporter.warn("Could not reach Galaxy (%s)." % exc)
            return None


class PreflightCheck(ABC):
    """Abstract release pre-flight check."""

    @abstractmethod
    def run(self, metadata: GalaxyMetadata, reporter: Reporter) -> bool:
        """Return True if the check passes, False to refuse the release."""


class SemverCheck(PreflightCheck):
    """Refuses a version that ansible-core's SemanticVersion rejects."""

    def run(self, metadata: GalaxyMetadata, reporter: Reporter) -> bool:
        try:
            from ansible.utils.version import SemanticVersion
        except ImportError as exc:
            raise PreflightCannotRunError(
                "ansible-core is required: pip install ansible-core"
            ) from exc

        version = metadata.version
        if version:
            try:
                SemanticVersion(version)
                reporter.info("Version %s is valid semver." % version)
                return True
            except ValueError:
                pass

        reporter.error(
            "Version %r in galaxy.yml is not valid semantic versioning. "
            "Galaxy rejects it at import, after the tag is already spent." % version
        )
        return False


class TagMatchCheck(PreflightCheck):
    """Refuses a git tag whose version differs from galaxy.yml."""

    def __init__(self, tag: Optional[str]) -> None:
        self._tag = tag

    def run(self, metadata: GalaxyMetadata, reporter: Reporter) -> bool:
        if self._tag is None:
            reporter.info("No tag given and GITHUB_REF_NAME is unset; skipping the tag check.")
            return True

        stripped = self._tag[1:] if self._tag.startswith("v") else self._tag
        reporter.info(
            "tag=%s (version %s) galaxy.yml=%s" % (self._tag, stripped, metadata.version)
        )
        if stripped == metadata.version:
            return True

        reporter.error(
            "Tag %s does not match the galaxy.yml version %s."
            % (self._tag, metadata.version)
        )
        reporter.error(
            "Bump galaxy.yml and re-tag, or tag v%s." % metadata.version
        )
        return False


class NotPublishedCheck(PreflightCheck):
    """Refuses a collection version that Galaxy already holds."""

    def __init__(self, client: GalaxyApiClient, timeout: float = 30.0) -> None:
        self._client = client
        self._timeout = timeout

    def run(self, metadata: GalaxyMetadata, reporter: Reporter) -> bool:
        code = self._client.fetch_status(metadata, self._timeout, reporter)

        if code == 404:
            reporter.info(
                "Galaxy does not hold %s %s yet." % (metadata.fqcn, metadata.version)
            )
            return True

        if code == 200:
            reporter.error(
                "%s %s is already published on Galaxy." % (metadata.fqcn, metadata.version)
            )
            reporter.error("Galaxy will not accept it again. Bump galaxy.yml and re-tag.")
            return False

        # Anything else is Galaxy being unreachable or unhappy, which is not evidence
        # that the version is taken. Refusing here would block releases on someone
        # else's outage; the publish step fails loudly enough if the version is gone.
        reporter.warn(
            "Could not confirm whether %s %s is published (HTTP %s); continuing."
            % (metadata.fqcn, metadata.version, code)
        )
        return True


class ReleasePreflight:
    """Runs all release pre-flight checks and summarizes the verdict."""

    def __init__(self, checks: Sequence[PreflightCheck], reporter: Reporter) -> None:
        self._checks = list(checks)
        self._reporter = reporter

    def execute(self, metadata: GalaxyMetadata) -> ExitCode:
        self._reporter.info(
            "Collection %s version %s" % (metadata.fqcn, metadata.version)
        )
        # Run every check rather than stopping at the first, so one run reports all
        # reasons the release is refused instead of one per attempt.
        outcomes = [check.run(metadata, self._reporter) for check in self._checks]
        if all(outcomes):
            self._reporter.info(
                "Pre-flight passed; %s %s is safe to publish."
                % (metadata.fqcn, metadata.version)
            )
            return ExitCode.OK
        return ExitCode.REFUSED


class ReleasePreflightCLI:
    """Command-line entrypoint wiring arguments, checks, and exit codes."""

    def __init__(
        self,
        reporter: Optional[Reporter] = None,
        client: Optional[GalaxyApiClient] = None,
    ) -> None:
        self._reporter = reporter or Reporter()
        self._client = client or GalaxyApiClient()

    @staticmethod
    def build_parser() -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            description="Refuse a collection release that Galaxy cannot undo."
        )
        parser.add_argument(
            "--galaxy-yml",
            default="galaxy.yml",
            help="Path to galaxy.yml (default: %(default)s).",
        )
        parser.add_argument(
            "--tag",
            default=os.environ.get("GITHUB_REF_NAME"),
            help="Release tag to check against galaxy.yml. Defaults to GITHUB_REF_NAME.",
        )
        parser.add_argument(
            "--timeout",
            type=float,
            default=30.0,
            help="Seconds to wait for Galaxy (default: %(default)s).",
        )
        parser.add_argument(
            "--skip-galaxy",
            action="store_true",
            help="Skip the already-published check; do not reach the network.",
        )
        return parser

    def run(self, argv: Optional[Sequence[str]] = None) -> int:
        args = self.build_parser().parse_args(argv)
        try:
            metadata = GalaxyMetadata.from_file(args.galaxy_yml)
            checks: list[PreflightCheck] = [
                SemverCheck(),
                TagMatchCheck(args.tag),
            ]
            if args.skip_galaxy:
                self._reporter.info(
                    "Skipping the Galaxy already-published check as requested."
                )
            else:
                checks.append(NotPublishedCheck(self._client, timeout=args.timeout))
            return int(ReleasePreflight(checks, self._reporter).execute(metadata))
        except PreflightCannotRunError as exc:
            self._reporter.error(str(exc))
            return int(ExitCode.CANNOT_RUN)


def main(argv: Optional[Sequence[str]] = None) -> int:
    return ReleasePreflightCLI().run(argv)


if __name__ == "__main__":
    sys.exit(main())

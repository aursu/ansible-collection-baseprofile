# Changelog

All notable changes to `aursu.baseprofile` are documented here.

This project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-12-07

### Added

- **Module `sysctl_file`** - owns one file in `/etc/sysctl.d` whole (`root:root 0644`), rendered
  from `reason` (a comment wrapped at 76 characters) and `settings`. Reads every parameter's
  running value from `/proc/sys` and writes there only the ones that differ, whether or not the
  file changed; reads each back and fails if the kernel holds another value. An unknown
  parameter fails before anything is written. Check and diff mode cover both the file and the
  running values. `state: absent` removes the file.

  Why it exists: a kernel parameter set by hand on a Docker host (inotify instances for kind)
  had to come under Ansible. `ansible.posix.sysctl` edits lines inside a file and leaves the
  rest unowned; a template plus `sysctl -p` needed a register, a command and a list comparison
  in `when:` to notice a drifted running value.

- **Role `sysctl`** - a loop over `sysctl_files` (`{name: {reason, settings, state}}`).

## [1.0.0] - 2026-11-20

### Added

- **Module `kernel_cleanup`** - removes old kernels by a retention policy: keep the newest
  `keep_last` kernels (default 2), or only the newest with `latest_only` (which wins), and always
  the running one. Purges every package carrying a removed kernel's ABI version with
  `apt-get purge`, then reads the inventory again and fails if a removed kernel is still there.
  Check mode reports what would be removed. Debian and Ubuntu.

  It reads the installed kernels itself, through `aursu.general`'s `module_utils/kernels.py`
  (hence `aursu.general >= 1.8.0`), never from a previous task's output.

  Why it exists: on 2026-11-20 a host with a 442 MB `/boot` held four kernels of ~105 MB each,
  and a package install failed rebuilding the initramfs with "No space left on device".

- **Role `kernel_cleanup`** - a thin wrapper with `kernel_cleanup_latest_only` and
  `kernel_cleanup_keep_last`.

- CI: unit tests, blocking `ansible-lint`, `ansible-doc` of every module; release by tag with
  the pre-flight from `aursu.lvm_setup`.

[1.1.0]: https://github.com/aursu/ansible-collection-baseprofile/releases/tag/v1.1.0
[1.0.0]: https://github.com/aursu/ansible-collection-baseprofile/releases/tag/v1.0.0

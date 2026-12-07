# 02 — `sysctl_file`: one sysctl.d file owned whole, the running kernel held to it

| | |
|---|---|
| Release | 1.1.0 (2026-12-07) |
| PR | `feature/sysctl-file` |

## What

The module `aursu.baseprofile.sysctl_file` and the role `sysctl`, a loop over
`sysctl_files`. Each entry is one file in `/etc/sysctl.d`, written whole from
`reason` and `settings`; the module also holds the running kernel to it.

## Why — the goal

On 2026-12-07 a Docker host running kind clusters needed
`fs.inotify.max_user_instances` above the kernel default of 128 (containerd in
a kind node failed with "failed to create inotify fd: too many open files" and
core-dumped). The value was first set by hand, against the rule that hosts
change only through Ansible, and then brought under a project-local role:
a template, `sysctl -n` with `register`, and `sysctl -p` behind a `when:` that
compared a list of strings. Alexander: turn that into a proper Python module.
It belongs here, next to `kernel_cleanup`: base host state that changes.

## How it works

`SysctlFile.run()`:

1. **Validate.** `name` is a plain `*.conf` (no directory); every key is in
   dotted form (`^[A-Za-z0-9_]+(\.[A-Za-z0-9_-]+)+$`); every value a non-empty
   string or an integer (`bool` refused: YAML `true` would become `True`).
   Values are normalised to single spaces.
2. **Render** in Python: a "Managed by Ansible" line, `reason` wrapped with
   `textwrap.wrap(…, 76)` as `# ` comments, then `key = value` in the order given.
3. **Read** the file on disk and every running value from
   `/proc/sys/<key with dots as slashes>`; whitespace normalised, so the tabs
   of a multi-number parameter compare equal to spaces. An unknown parameter
   fails here, before anything is written.
4. **Act** (not in check mode): the file atomically (`mkstemp` in the same
   directory, `0644`, `atomic_move`) when its content differs, or removed with
   `state: absent`; then only the **drifted** parameters are written to
   `/proc/sys`, each read back — a value the kernel refuses or clamps fails
   the task.
5. **Ownership** `root:root 0644` through `set_fs_attributes_if_different` when
   the file exists.
6. **Report** `changed`, `file_changed`, `changed_keys`, and a diff of two
   blocks: the file, and the running values that change.

A changed comment alone rewrites the file and touches nothing in the kernel.
A running value changed by hand (`sysctl -w`) is put back without rewriting the
file.

## Where it is defined

| File | What |
|---|---|
| `plugins/modules/sysctl_file.py` | the module: `SysctlFile`, `normalised()`, `HEADER`, `KEY`, `NAME` |
| `roles/sysctl/` | `sysctl_files` in `defaults/`, the loop in `tasks/`, README |
| `tests/unit/plugins/modules/test_sysctl_file.py` | 10 tests on a temporary `sysctl.d` and a fake `/proc/sys` (constructor arguments, not module options) |
| `.github/workflows/test.yml` | `ansible-doc` now renders `sysctl_file` too |

## Rejected alternatives

- **`ansible.posix.sysctl`**: edits one `key=value` line inside a file and keeps
  everything else there, so a file is never owned whole; one task per key.
- **Template + `sysctl -p`** (the project-local role this replaces): the drift
  check is a register plus a list comparison in `when:`, logic in YAML; check
  mode skips the load, so a dry run cannot show drift.
- **`sysctl -p <file>` to apply**: rewrites every parameter of the file on any
  change, and reports success for a value the kernel clamped. Writing
  `/proc/sys` per drifted key and reading it back is exact.
- **Reverting running values on `state: absent`**: the module does not know
  what the value was before; the kernel default returns at the next boot.
- **A collection of its own**: CI, release and a pin for one module;
  `baseprofile` is where state-changing base configuration lives.

## Verified by

- Unit tests: 24 passed (14 `kernel_cleanup`, 10 `sysctl_file`) in
  `ghcr.io/aursu/rockylinux:10.3.20261112.0-ansible`, laid out as in CI with
  `aursu.general` 1.8.0; `ansible-doc aursu.baseprofile.sysctl_file` renders.
- `ansible-lint roles/`: 0 failures, 0 warnings, profile `production`.
- `ansible-galaxy collection build` → `aursu-baseprofile-1.1.0.tar.gz`.

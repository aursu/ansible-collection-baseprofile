# Ansible Collection - aursu.baseprofile

Base configuration of a host: modules and roles that **change** state, the
counterpart of the read-only facts collection `aursu.general`. A module here
reads the state it needs itself, at the moment it acts, through `aursu.general`'s
`module_utils` - never from an earlier task's registered output.

## Content

| Kind | Name | What |
|---|---|---|
| module | `kernel_cleanup` | Remove old kernels by policy: `latest_only` or `keep_last: N`, always keeping the running one; verifies after purging. |
| role | `kernel_cleanup` | Thin wrapper: `kernel_cleanup_latest_only`, `kernel_cleanup_keep_last`, `kernel_cleanup_boot_dir`. See `roles/kernel_cleanup/README.md`. |
| module | `sysctl_file` | One file in `/etc/sysctl.d` owned whole; the running kernel held to it through `/proc/sys`, only differing parameters written and read back. |
| role | `sysctl` | Loop over `sysctl_files`. See `roles/sysctl/README.md`. |
| module_utils | `base`, `kernel_cleanup`, `sysctl_file` | Structured OOP domain layer: exceptions, command runners, value objects, validators, renderers, stores, and reconciliation services. |

## Requirements

- `aursu.general >= 1.8.0` (declared in `galaxy.yml`).
- Debian or Ubuntu for `kernel_cleanup`; any Linux for `sysctl_file`.

## Testing

```sh
mkdir -p /tmp/c/ansible_collections/aursu && ln -s "$PWD" /tmp/c/ansible_collections/aursu/baseprofile
ansible-galaxy collection install "aursu.general:==1.8.0" -p /tmp/c
cd /tmp/c/ansible_collections/aursu/baseprofile

# Unit and functional tests
PYTHONPATH=/tmp/c python -m pytest tests/unit tests/functional -v

# Integration tests (real ansible-playbook runs against roles and modules)
ANSIBLE_COLLECTIONS_PATH=/tmp/c python -m pytest tests/integration -v
```

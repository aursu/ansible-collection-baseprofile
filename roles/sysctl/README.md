# Ansible Role: sysctl

Kernel parameters in `/etc/sysctl.d`: one file per entry of `sysctl_files`,
each written whole by the module `aursu.baseprofile.sysctl_file`, which also
holds the running kernel to it — it writes to `/proc/sys` only the parameters
whose running value differs, reads them back, and fails if the kernel holds
another value.

## Variables

| Variable | Default | Meaning |
|---|---|---|
| `sysctl_files` | `{}` | `{<file name>: {reason: <text>, settings: {<parameter>: <value>}, state: present\|absent}}` |

A parameter belongs in one file only: the role does not look at files it
does not own, and of two files setting one parameter the later one wins at
boot.

## Example

```yaml
- hosts: all
  become: true
  roles:
    - role: aursu.baseprofile.sysctl
      vars:
        sysctl_files:
          60-inotify-kind.conf:
            reason: containerd in a kind node runs out of inotify instances at 128.
            settings:
              fs.inotify.max_user_instances: 512
              fs.inotify.max_user_watches: 253727
```

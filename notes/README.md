# Development notes — aursu.baseprofile

One note per change: what it is, why it was made, how it works, where each part
is defined, and the alternatives that lost. Numbered in the order the changes
landed. Not part of the published collection (`build_ignore`).

| # | Release | Subject |
|---|---|---|
| [01](01-kernel-cleanup.md) | 1.0.0 | `kernel_cleanup`: old kernels removed by a retention policy |
| [02](02-sysctl-file.md) | 1.1.0 | `sysctl_file`: one sysctl.d file owned whole, the running kernel held to it |

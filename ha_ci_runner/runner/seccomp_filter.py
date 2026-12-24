"""Writes the BPF filter every slot process runs under, on top of Docker's own profile."""
import errno
import sys

import seccomp

BLOCKED = """
acct add_key bpf chroot clock_adjtime clock_settime delete_module fanotify_init finit_module fsconfig
fsmount fsopen fspick init_module io_uring_enter io_uring_register io_uring_setup kcmp kexec_file_load
kexec_load keyctl lookup_dcookie mount mount_setattr move_mount move_pages name_to_handle_at nfsservctl
open_by_handle_at open_tree perf_event_open pidfd_getfd pivot_root process_madvise process_vm_readv
process_vm_writev ptrace quotactl quotactl_fd reboot request_key setdomainname sethostname setns settimeofday
swapoff swapon syslog umount2 unshare userfaultfd vhangup
""".split()
NEW_NAMESPACES = 0x7E020000  # CLONE_NEW{NS,CGROUP,UTS,IPC,USER,PID,NET}
AF_UNIX, AF_INET, AF_INET6, AF_NETLINK = 1, 2, 10, 16


def main():
    rules = seccomp.SyscallFilter(seccomp.ALLOW)
    denied = seccomp.ERRNO(errno.EPERM)
    for name in BLOCKED:
        try:
            rules.add_rule(denied, name)
        except (RuntimeError, ValueError) as error:
            print(f'seccomp: {name} is unknown here ({error})', file=sys.stderr)
    # clone3 hides its flags in memory: ENOSYS makes libc fall back to clone, whose flags are checked.
    rules.add_rule(seccomp.ERRNO(errno.ENOSYS), 'clone3')
    for bit in (1 << shift for shift in range(32) if NEW_NAMESPACES >> shift & 1):
        rules.add_rule(denied, 'clone', seccomp.Arg(0, seccomp.MASKED_EQ, bit, bit))
    # Only the socket families an ordinary program needs; no packet, vsock, crypto or bluetooth sockets.
    allowed = {AF_UNIX, AF_INET, AF_INET6, AF_NETLINK}
    # The kernel reads the family as 32 bits, so the comparison ignores the upper half of the register.
    # Families from 64 up do not exist; the kernel refuses them itself.
    for family in range(0, 64):
        if family not in allowed:
            rules.add_rule(denied, 'socket', seccomp.Arg(0, seccomp.MASKED_EQ, 0xFFFFFFFF, family))
    with open(sys.argv[1], 'wb') as output:
        rules.export_bpf(output)


if __name__ == '__main__':
    main()

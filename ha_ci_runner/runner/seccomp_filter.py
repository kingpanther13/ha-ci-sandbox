"""Writes the filter every slot process runs under. Home Assistant starts add-ons without Docker's own
system-call filter, so this one has to be complete: it allows what an ordinary program needs and
nothing else. The list is Docker's default profile for a container without capabilities, minus process
tracing and the calls below that take arguments worth checking."""
import errno
import sys

import seccomp

ALLOWED = """
_llseek _newselect accept accept4 access adjtimex alarm arch_prctl bind brk cachestat capget capset chdir
chmod chown chown32 clock_adjtime clock_adjtime64 clock_getres clock_getres_time64 clock_gettime
clock_gettime64 clock_nanosleep clock_nanosleep_time64 close close_range connect copy_file_range creat dup
dup2 dup3 epoll_create epoll_create1 epoll_ctl epoll_ctl_old epoll_pwait epoll_pwait2 epoll_wait
epoll_wait_old eventfd eventfd2 execve execveat exit exit_group faccessat faccessat2 fadvise64 fadvise64_64
fanotify_mark fchdir fchmod fchmodat fchmodat2 fchown fchown32 fchownat fcntl fcntl64 fdatasync
fgetxattr flistxattr flock fork fremovexattr fsetxattr fstat fstat64 fstatat64 fstatfs fstatfs64 fsync
ftruncate ftruncate64 futex futex_requeue futex_time64 futex_wait futex_waitv futex_wake futimesat
get_robust_list get_thread_area getcpu getcwd getdents getdents64 getegid getegid32 geteuid geteuid32 getgid
getgid32 getgroups getgroups32 getitimer getpeername getpgid getpgrp getpid getppid getpriority getrandom
getresgid getresgid32 getresuid getresuid32 getrlimit getrusage getsid getsockname getsockopt gettid
gettimeofday getuid getuid32 getxattr getxattrat inotify_add_watch inotify_init inotify_init1
inotify_rm_watch io_cancel io_destroy io_getevents io_pgetevents io_pgetevents_time64 io_setup io_submit
ioprio_get ioprio_set ipc kill landlock_add_rule landlock_create_ruleset landlock_restrict_self lchown
lchown32 lgetxattr link linkat listen listmount listxattr listxattrat llistxattr lremovexattr lseek
lsetxattr lstat lstat64 madvise map_shadow_stack membarrier memfd_create mincore mkdir mkdirat mknod mknodat
mlock mlock2 mlockall mmap mmap2 mprotect mq_getsetattr mq_notify mq_open mq_timedreceive
mq_timedreceive_time64 mq_timedsend mq_timedsend_time64 mq_unlink mremap mseal msgctl msgget msgrcv msgsnd
msync munlock munlockall munmap nanosleep newfstatat open openat openat2 pause pidfd_open pidfd_send_signal
pipe pipe2 pkey_alloc pkey_free pkey_mprotect poll ppoll ppoll_time64 prctl pread64 preadv preadv2 prlimit64
process_mrelease pselect6 pselect6_time64 pwrite64 pwritev pwritev2 read readahead readlink readlinkat readv
recv recvfrom recvmmsg recvmmsg_time64 recvmsg remap_file_pages removexattr removexattrat rename renameat
renameat2 restart_syscall rmdir rseq rt_sigaction rt_sigpending rt_sigprocmask rt_sigqueueinfo rt_sigreturn
rt_sigsuspend rt_sigtimedwait rt_sigtimedwait_time64 rt_tgsigqueueinfo sched_get_priority_max
sched_get_priority_min sched_getaffinity sched_getattr sched_getparam sched_getscheduler
sched_rr_get_interval sched_rr_get_interval_time64 sched_setaffinity sched_setattr sched_setparam
sched_setscheduler sched_yield seccomp select semctl semget semop semtimedop semtimedop_time64 send sendfile
sendfile64 sendmmsg sendmsg sendto set_robust_list set_thread_area set_tid_address setfsgid setfsgid32
setfsuid setfsuid32 setgid setgid32 setgroups setgroups32 setitimer setpgid setpriority setregid setregid32
setresgid setresgid32 setresuid setresuid32 setreuid setreuid32 setrlimit setsid setsockopt setuid setuid32
setxattr setxattrat shmat shmctl shmdt shmget shutdown sigaltstack signalfd signalfd4 sigprocmask sigreturn
splice stat stat64 statfs statfs64 statmount statx symlink symlinkat sync sync_file_range syncfs sysinfo tee
tgkill time timer_create timer_delete timer_getoverrun timer_gettime timer_gettime64 timer_settime
timer_settime64 timerfd_create timerfd_gettime timerfd_gettime64 timerfd_settime timerfd_settime64 times
tkill truncate truncate64 ugetrlimit umask uname unlink unlinkat uretprobe utime utimensat utimensat_time64
utimes vfork vmsplice wait4 waitid waitpid write writev
""".split()
# Known calls that are refused outright. Any other call answers "not implemented", so that a library
# trying a newer one falls back instead of failing.
REFUSED = """
add_key bpf chroot fsmount fsopen init_module io_uring_setup kexec_load keyctl mount move_mount open_by_handle_at
open_tree perf_event_open pivot_root process_vm_readv process_vm_writev ptrace reboot request_key setns
swapon umount2 unshare userfaultfd
""".split()
NEW_NAMESPACES = 0x7E020000  # CLONE_NEW{NS,CGROUP,UTS,IPC,USER,PID,NET}
FAMILIES = (1, 2, 10, 16)  # unix, IPv4, IPv6, netlink; no packet, vsock, crypto or bluetooth sockets
PERSONALITIES = (0x0, 0x0008, 0x20000, 0x20008, 0xFFFFFFFF)


def main():
    rules = seccomp.SyscallFilter(seccomp.ERRNO(errno.ENOSYS))
    unknown = []
    for name in ALLOWED:
        try:
            rules.add_rule(seccomp.ALLOW, name)
        except (RuntimeError, ValueError):
            unknown.append(name)  # newer than this libseccomp: stays "not implemented"
    for name in REFUSED:
        rules.add_rule(seccomp.ERRNO(errno.EPERM), name)
    # Space must be written to be taken, so that it is counted; libc's posix_fallocate falls back to writing.
    rules.add_rule(seccomp.ERRNO(errno.EOPNOTSUPP), 'fallocate')
    # The type byte of an ioctl: 0x54 is terminals and FIO*, 0x89 sockets. The file-system ones, which can
    # also reserve space, stay out.
    for kind in (0x5400, 0x8900):
        rules.add_rule(seccomp.ALLOW, 'ioctl', seccomp.Arg(1, seccomp.MASKED_EQ, 0xFF00, kind))
    # clone3 hides its flags in memory, so it stays "not implemented" and libc falls back to clone.
    rules.add_rule(seccomp.ALLOW, 'clone', seccomp.Arg(0, seccomp.MASKED_EQ, NEW_NAMESPACES, 0))
    # The kernel reads the family as 32 bits, so the comparison ignores the upper half of the register.
    for family in FAMILIES:
        rules.add_rule(seccomp.ALLOW, 'socket', seccomp.Arg(0, seccomp.MASKED_EQ, 0xFFFFFFFF, family))
    rules.add_rule(seccomp.ALLOW, 'socketpair', seccomp.Arg(0, seccomp.MASKED_EQ, 0xFFFFFFFF, 1))
    for value in PERSONALITIES:
        rules.add_rule(seccomp.ALLOW, 'personality', seccomp.Arg(0, seccomp.EQ, value))
    with open(sys.argv[1], 'wb') as output:
        rules.export_bpf(output)
    print(f'seccomp: {len(ALLOWED) - len(unknown)} calls allowed; not known here: {" ".join(unknown) or "none"}')


if __name__ == '__main__':
    main()

"""Builds the command line for one sandboxed process of a slot, and removes everything a slot left behind.

A sandboxed process has: its own network namespace with loopback only, its own PID/IPC/UTS/mount
namespaces, a private root made of the image's read-only /usr plus the slot's own folders, an unprivileged
user of its own, no capabilities, no way to gain any, and a system-call filter. It never sees /data, the
options file, the share, another slot, or the add-on's network."""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time

HERE = Path(__file__).resolve().parent
SECCOMP = HERE / 'seccomp.bpf'
APP_UID, GATE_UID = 20000, 21000
TUNNEL_UID = 22000
CORES_PER_SLOT = 2
JAVA = '/opt/java'
OWN_FOLDERS = {'usr', 'bin', 'sbin', 'lib', 'lib64', 'opt', 'proc', 'dev', 'run', 'etc', 'bundle', 'in', 'job', 'work', 'tmp', 'results', 'state', 'new'}


def app_uid(slot):
    return APP_UID + slot


def gate_uid(slot):
    return GATE_UID + slot


def _cores(slot):
    """Two CPUs per slot, counted from the last one, so the first CPUs stay free of this work."""
    available = sorted(os.sched_getaffinity(0), reverse=True)
    start = (slot - 1) * CORES_PER_SLOT
    return ','.join(str(available[(start + offset) % len(available)]) for offset in range(CORES_PER_SLOT))


def write_etc(folder, slot, hostname, loopback_hosts, egress_hosts):
    folder.mkdir(mode=0o755)
    uid = app_uid(slot)
    hosts = [f'127.0.0.1 localhost {hostname} ' + ' '.join(loopback_hosts)]
    hosts += [f'127.0.0.{11 + index} {name}' for index, name in enumerate(egress_hosts)]
    (folder / 'hosts').write_text('\n'.join(hosts) + '\n')
    (folder / 'resolv.conf').write_text('')
    (folder / 'nsswitch.conf').write_text('passwd: files\ngroup: files\nhosts: files\n')
    (folder / 'passwd').write_text(f'root:x:0:0::/nonexistent:/bin/false\nrunner:x:{uid}:{uid}::/work:/bin/sh\n')
    (folder / 'group').write_text(f'root:x:0:\nrunner:x:{uid}:\n')


def command(slot, *, etc, binds, environment, argv, hostname, seccomp_fd, chdir='/work'):
    """argv runs as the slot's user. binds: (source, target, writable)."""
    uid = str(app_uid(slot))
    bwrap = ['bwrap', '--unshare-pid', '--unshare-ipc', '--unshare-uts', '--unshare-cgroup-try',
             '--hostname', hostname, '--die-with-parent', '--new-session', '--clearenv',
             '--ro-bind', '/usr', '/usr', '--symlink', 'usr/bin', '/bin', '--symlink', 'usr/sbin', '/sbin',
             '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib64', '/lib64',
             '--ro-bind', JAVA, JAVA, '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/run', '--dir', '/etc']
    for name in ('ssl', 'alternatives', 'ld.so.cache', 'ld.so.conf', 'ld.so.conf.d', 'fonts'):
        bwrap += ['--ro-bind-try', f'/etc/{name}', f'/etc/{name}']
    for path in sorted(Path(etc).iterdir()):
        bwrap += ['--ro-bind', str(path), f'/etc/{path.name}']
    for source, target, writable in binds:
        bwrap += ['--bind' if writable else '--ro-bind', str(source), target]
    variables = {'PATH': f'{JAVA}/openjdk/bin:/usr/local/bin:/usr/bin:/bin', 'HOME': '/work', 'LANG': 'C.UTF-8',
                 'LC_ALL': 'C.UTF-8', 'JAVA_HOME': f'{JAVA}/openjdk', 'TMPDIR': '/tmp', **environment}
    for name, value in variables.items():
        bwrap += ['--setenv', name, value]
    bwrap += ['--chdir', chdir, '--cap-drop', 'ALL', '--cap-add', 'CAP_SETUID', '--cap-add', 'CAP_SETGID',
              '--cap-add', 'CAP_SETPCAP', '--seccomp', str(seccomp_fd), '--',
              'setpriv', '--reuid', uid, '--regid', uid, '--clear-groups', '--no-new-privs',
              '--inh-caps=-all', '--ambient-caps=-all', '--bounding-set=-all', '--',
              'prlimit', '--nproc=2048', '--nofile=16384', '--fsize=2147483648', '--core=0', '--', *argv]
    return ['unshare', '--net', '--mount', '--propagation', 'private', '--', 'taskset', '--cpu-list', _cores(slot),
            'nice', '-n', '10', 'ionice', '-c', '2', '-n', '7', str(HERE / 'namespace.sh'), *bwrap]


def start(slot, log, egress='', **options):
    seccomp_fd = os.open(SECCOMP, os.O_RDONLY)
    try:
        return subprocess.Popen(command(slot, seccomp_fd=seccomp_fd, **options), stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, pass_fds=(seccomp_fd,), start_new_session=True, close_fds=True,
                                env={'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'EGRESS': egress})
    finally:
        os.close(seccomp_fd)


def stop(process, grace=10):
    if process is None:
        return
    for sent in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sent)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=grace)
            if sent == signal.SIGKILL:
                return
        except subprocess.TimeoutExpired:
            continue


def processes(uid):
    """PIDs whose real user is uid."""
    found = []
    for entry in Path('/proc').iterdir():
        if entry.name.isdigit():
            try:
                if (entry / 'status').read_text().split('\nUid:\t', 1)[1].split('\t', 1)[0] == str(uid):
                    found.append(int(entry.name))
            except (OSError, IndexError):
                continue
    return found


def memory_mb(uid):
    total = 0
    for pid in processes(uid):
        try:
            total += int(Path(f'/proc/{pid}/status').read_text().split('\nVmRSS:', 1)[1].split()[0])
        except (OSError, ValueError, IndexError):
            continue
    return total // 1024


def purge(slot, folder):
    """Kill every process of the slot's users and delete its folder. True when nothing is left."""
    for _ in range(20):
        left = processes(app_uid(slot)) + processes(gate_uid(slot))
        if not left:
            break
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.5)
    shutil.rmtree(folder, ignore_errors=True)
    return not folder.exists() and not processes(app_uid(slot)) and not processes(gate_uid(slot))

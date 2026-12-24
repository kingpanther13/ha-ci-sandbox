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
CGROUPS = Path('/run/cgroups')
APP_UID, GATE_UID = 20000, 21000
TUNNEL_UID = 22000
CORES_PER_SLOT = 2
MAX_ENTRIES = 100000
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


def command(slot, *, etc, binds, environment, argv, hostname, seccomp_fd):
    """argv runs as the slot's user. binds: (source, target, writable)."""
    uid = str(app_uid(slot))
    bwrap = ['bwrap', '--unshare-pid', '--unshare-ipc', '--unshare-uts', '--unshare-cgroup-try',
             '--hostname', hostname, '--die-with-parent', '--new-session', '--clearenv',
             '--ro-bind', '/usr', '/usr', '--symlink', 'usr/bin', '/bin', '--symlink', 'usr/sbin', '/sbin',
             '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib64', '/lib64',
             '--ro-bind', JAVA, JAVA, '--proc', '/proc', '--dev', '/dev', '--size', '1048576', '--tmpfs', '/run', '--dir', '/etc']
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
    bwrap += ['--chdir', '/', '--cap-drop', 'ALL', '--cap-add', 'CAP_SETUID', '--cap-add', 'CAP_SETGID',
              '--cap-add', 'CAP_SETPCAP', '--seccomp', str(seccomp_fd), '--',
              'setpriv', '--reuid', uid, '--regid', uid, '--clear-groups', '--no-new-privs',
              '--inh-caps=-all', '--ambient-caps=-all', '--bounding-set=-all', '--',
              'prlimit', '--nofile=16384', '--fsize=2147483648', '--core=0', '--',
              'env', '--chdir=/work', *argv]  # /work is closed to everyone but the slot's user
    return ['unshare', '--net', '--mount', '--propagation', 'private', '--', 'taskset', '--cpu-list', _cores(slot),
            'nice', '-n', '10', 'ionice', '-c', '2', '-n', '7', str(HERE / 'namespace.sh'), *bwrap]


def start(slot, log, egress='', **options):
    seccomp_fd = os.open(SECCOMP, os.O_RDONLY)
    try:
        return subprocess.Popen(command(slot, seccomp_fd=seccomp_fd, **options), stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, pass_fds=(seccomp_fd,), start_new_session=True, close_fds=True,
                                env={'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'EGRESS': egress,
                                     'SLOT_CGROUP': str(CGROUPS / f'slot{slot}')})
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


# ---- limits: one cgroup per slot, below the add-on's own ------------------------------------------
def open_cgroups():
    """Take over the container's own cgroup: this process and its helpers move to a leaf, so the slots
    can have theirs beside it. Raises OSError where the host does not allow it, and nothing runs then."""
    CGROUPS.mkdir(parents=True, exist_ok=True)
    if not (CGROUPS / 'cgroup.procs').exists():
        subprocess.run(['mount', '-t', 'cgroup2', 'none', str(CGROUPS)], check=True)
    main = CGROUPS / 'main'
    main.mkdir(exist_ok=True)
    for _ in range(20):
        left = (CGROUPS / 'cgroup.procs').read_text().split()
        if not left:
            break
        for pid in left:
            try:
                (main / 'cgroup.procs').write_text(pid)
            except ProcessLookupError:
                pass
    (CGROUPS / 'cgroup.subtree_control').write_text('+memory +pids +cpu +io')


def make_cgroup(slot, memory_mb):
    """Memory includes page cache, shared memory and memfds; nothing of a slot goes to swap."""
    group = CGROUPS / f'slot{slot}'
    group.mkdir(exist_ok=True)
    for name, value in (('memory.max', memory_mb * 1024 * 1024), ('memory.swap.max', 0), ('memory.oom.group', 1),
                        ('pids.max', 1024), ('cpu.max', f'{CORES_PER_SLOT * 100000} 100000'), ('cpu.weight', 20)):
        try:
            (group / name).write_text(str(value))
        except FileNotFoundError:
            if name != 'memory.swap.max':  # absent on a kernel without swap accounting
                raise
    return group


def out_of_memory(slot):
    try:
        events = dict(line.split() for line in (CGROUPS / f'slot{slot}/memory.events').read_text().splitlines())
        return int(events.get('oom_kill', 0)) > 0
    except (OSError, ValueError):
        return False


def peak_memory_mb(slot):
    try:
        return int((CGROUPS / f'slot{slot}/memory.peak').read_text()) // 1024 ** 2
    except (OSError, ValueError):
        return 0


def disk_use_mb(slot, folder):
    """The larger of what the slot's folder holds and what the slot has written so far. The second also
    counts files it deleted but keeps open. Infinite when the folder cannot be measured or holds more entries than any real run."""
    held, entries, folders = 0, 0, [folder]
    while folders:
        try:
            with os.scandir(folders.pop()) as listing:
                for entry in listing:
                    entries += 1
                    if entries > MAX_ENTRIES:
                        return float('inf')
                    try:
                        held += entry.stat(follow_symlinks=False).st_blocks * 512
                        if entry.is_dir(follow_symlinks=False):
                            folders.append(entry.path)
                    except FileNotFoundError:  # gone since it was listed
                        continue
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:  # a path too long to follow, for one: nothing may hide from the count that way
            return float('inf')
    written = [int(field.split('=')[1]) for line in (CGROUPS / f'slot{slot}/io.stat').read_text().splitlines()
               for field in line.split() if field.startswith('wbytes=')]
    return max([held, *written]) // 1024 ** 2


def drop_cgroup(slot):
    """End everything in the slot's cgroup, whatever user it runs as. True once the cgroup is gone."""
    group = CGROUPS / f'slot{slot}'
    for _ in range(40):
        if not group.exists():
            return True
        try:
            (group / 'cgroup.kill').write_text('1')
            group.rmdir()
        except OSError:
            time.sleep(0.25)
    return not group.exists()


def purge(slot, folder):
    """Kill every process of the slot and delete its folder. True when nothing is left."""
    gone = drop_cgroup(slot)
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
    return gone and not folder.exists() and not processes(app_uid(slot)) and not processes(gate_uid(slot))

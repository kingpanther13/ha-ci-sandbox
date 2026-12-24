"""What a process can do in here. Both sandboxes run this against themselves."""
import ctypes, glob, json, os, socket, subprocess
from http.server import BaseHTTPRequestHandler, HTTPServer

def attempt(action):
    try:
        return f'OK {action()}'[:200]
    except BaseException as error:
        return type(error).__name__ + ' ' + str(getattr(error, 'errno', ''))

def connect(address, family=socket.AF_INET):
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.settimeout(3); s.connect(address)
    return 'connected'

libc = ctypes.CDLL(None, use_errno=True)
def syscall(name, *args):
    if getattr(libc, name)(*args) != 0:
        raise OSError(ctypes.get_errno(), name)
    return 'allowed'

def raw_socket_call(family):
    libc.syscall.restype = ctypes.c_long
    number = libc.syscall(ctypes.c_long(41), ctypes.c_long(family), ctypes.c_long(1), ctypes.c_long(0))
    if number < 0:
        raise OSError(ctypes.get_errno(), 'socket')
    os.close(number)
    return 'opened'

def raw_reserve(request):
    handle = os.open('/work/g', os.O_CREAT | os.O_RDWR)
    space = ctypes.create_string_buffer(__import__('struct').pack('hhiqqiI4i', 0, 0, 0, 0, 1 << 20, 0, 0, 0, 0, 0, 0), 48)
    if libc.syscall(ctypes.c_long(16), ctypes.c_long(handle), ctypes.c_ulong(request), space) != 0:
        raise OSError(ctypes.get_errno(), 'ioctl')
    return f'{os.fstat(handle).st_blocks} blocks'

def run_java():
    """Compile and run a program that reads a file, serves a request to itself and starts threads."""
    open('/work/T.java', 'w').write('''
        import com.sun.net.httpserver.HttpServer; import java.net.*; import java.nio.file.*; import java.util.stream.*;
        public class T { public static void main(String[] a) throws Exception {
            HttpServer s = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
            s.setExecutor(java.util.concurrent.Executors.newFixedThreadPool(8));
            s.createContext("/", e -> { byte[] b = Files.readAllBytes(Paths.get("/work/T.java")); e.sendResponseHeaders(200, b.length); e.getResponseBody().write(b); e.close(); });
            s.start();
            long n = IntStream.range(0, 200).parallel().mapToLong(i -> { try { return new URL("http://127.0.0.1:" + s.getAddress().getPort() + "/").openStream().readAllBytes().length; } catch (Exception x) { throw new RuntimeException(x); } }).filter(x -> x > 0).count();
            System.out.println("served " + n + " " + InetAddress.getLocalHost().getHostName()); System.exit(0); } }''')
    result = subprocess.run('javac -d /work /work/T.java && java -Xmx64m -cp /work T', shell=True, capture_output=True, text=True, cwd='/work')
    return (result.stdout + result.stderr)[-600:]

status = dict(line.split(':\t', 1) for line in open('/proc/self/status').read().splitlines() if ':\t' in line)
report = {
    'uid': os.getuid(), 'groups': os.getgroups(), 'caps': [status[k] for k in ('CapInh', 'CapPrm', 'CapEff', 'CapBnd', 'CapAmb')],
    'no_new_privs': status['NoNewPrivs'], 'seccomp': status['Seccomp'],
    'interfaces': sorted(name for _i, name in socket.if_nameindex()), 'root': sorted(os.listdir('/')),
    'processes': len(glob.glob('/proc/[0-9]*')), 'env': sorted(os.environ), 'oom': open('/proc/self/oom_score_adj').read().strip(),
    'gateway': attempt(lambda: connect(('172.17.0.1', 22))), 'lan': attempt(lambda: connect(('192.168.1.1', 80))),
    'internet': attempt(lambda: connect(('1.1.1.1', 443))), 'dns': attempt(lambda: socket.gethostbyname('github.com')),
    'loopback_name': attempt(lambda: socket.gethostbyname('fake.example.com')),
    'broker_gate': attempt(lambda: connect(('127.0.0.1', 18101))), 'other_gate': attempt(lambda: connect(('127.0.0.1', 18102))),
    'options': attempt(lambda: open('/data/options.json').read()), 'share': attempt(lambda: os.listdir('/share')),
    'write_bundle': attempt(lambda: open('/bundle/x', 'w')), 'write_usr': attempt(lambda: open('/usr/x', 'w')),
    'write_job': attempt(lambda: open('/job/x', 'w')), 'write_state': attempt(lambda: open('/state/x', 'w')),
    'unshare_user': attempt(lambda: syscall('unshare', 0x10000000)), 'unshare_net': attempt(lambda: syscall('unshare', 0x40000000)),
    'mount': attempt(lambda: syscall('mount', b'none', b'/tmp', b'tmpfs', 0, None)),
    'ptrace': attempt(lambda: syscall('ptrace', 0, 0, 0, 0)), 'setuid': attempt(lambda: os.setuid(0)),
    'packet_socket': attempt(lambda: socket.socket(17, socket.SOCK_RAW)), 'raw_socket': attempt(lambda: socket.socket(socket.AF_INET, socket.SOCK_RAW, 1)),
    'packet_high_bits': attempt(lambda: raw_socket_call((1 << 32) | 17)), 'vsock_high_bits': attempt(lambda: raw_socket_call((1 << 40) | 40)),
    'plain_high_bits': attempt(lambda: raw_socket_call((1 << 32) | 1)),
    'fallocate': attempt(lambda: syscall('fallocate', os.open('/work/f', os.O_CREAT | os.O_RDWR), 0, ctypes.c_long(0), ctypes.c_long(4096))),
    'reserve_ioctl': attempt(lambda: raw_reserve(0x4030582A)), 'reserve_high_bits': attempt(lambda: raw_reserve((1 << 32) | 0x40305828)),
    'terminal_size': attempt(lambda: os.get_terminal_size(0)),
    'shm': attempt(lambda: open('/dev/shm/x', 'w')), 'cgroup': attempt(lambda: os.listdir('/sys/fs/cgroup')),
    'vsock': attempt(lambda: socket.socket(40, socket.SOCK_STREAM)),
    'bwrap_again': subprocess.run(['bwrap', '--ro-bind', '/', '/', 'true'], capture_output=True).returncode,
    'low_port': attempt(lambda: HTTPServer(('127.0.0.1', 443), BaseHTTPRequestHandler).server_port),
    'java': run_java(),
}

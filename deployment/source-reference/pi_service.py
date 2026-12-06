#!/usr/bin/env python3
"""Local Recalbox service control. Run through the system Python interpreter."""
import argparse
from collections import deque
from contextlib import contextmanager
import ctypes
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import pwd
import re
import selectors
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import struct
import sys
import tempfile
from threading import Lock
import time
from typing import NamedTuple

SHARE = Path('/recalbox/share')
SOURCE = '/dev/mmcblk0p2'
ROOT = SHARE / 'system/arcade-unified-phase65'
RUN = Path('/run/arcade-unified-phase65')
UPDATE_STATUS = Path('/run/arcade-unified-updates')
UPDATE_OWNER = 0
PERSISTENT_ROOT = Path('/overlay/arcade-updater')
PERSISTENT_SCRIPT = PERSISTENT_ROOT / 'persistent_update.py'
PERSISTENT_SCRATCH = Path('/run/arcade-updater')
OVERLAY_FLOOR = 8 * 1024 * 1024
OVERLAY_RESERVE = 1024 * 1024
SMB_CONFIG = Path('/etc/samba/smb.conf')
SMB_DYNAMIC = Path('/tmp/dynamic-share.conf')
PERSISTENT_ACTIVE = Path('/run/arcade-persistent-updates')
PERSISTENT_ENABLE = RUN / 'persistent-updates-enabled'
PERSISTENT_PORT = 8766
UPDATE_WORKER = Path('/run/arcade-unified-update-worker')
UPDATE_SOCKET = UPDATE_WORKER / 'request.sock'
UPDATE_PRIVATE = UPDATE_WORKER / 'private'
UPDATE_IDENTITY = UPDATE_WORKER / 'enable-web-identity'
UPDATE_UID = 45365
UPDATE_GID = 45365
UPDATE_ACTIONS = ('install', 'rollback')
UPDATE_CODE = re.compile(r'[0-9a-f]{32}', re.ASCII)
ARM_SECONDS = 120
ARM_ATTEMPTS = 5
SHA = re.compile(r'[a-f0-9]{64}')
RELEASE_NOTES = 'arcade-unified/deployment/APPLICATION_RELEASE_NOTES.txt'
UPDATE_PHASES = ('staged', 'switching', 'trial', 'confirmed', 'restored')

HOOK = SHARE / 'system/custom.sh'
NATIVE_HOOK = Path('/etc/init.d/S99custom')
STATE = SHARE / 'arcade-phase64-web-state'
IP = '192.0.2.1'
PORT = 8765
SERVICES = ('web', 'lcd')
TRUST = 'I_ACCEPT_SMB_SHARE_WRITERS_CAN_EXECUTE_CODE_AS_ROOT'
ID = re.compile(r'[a-z0-9][a-z0-9-]{0,63}', re.ASCII)
LOG_CAP = 256 * 1024
ENV = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'LANG': 'C', 'PYTHONDONTWRITEBYTECODE': '1'}
HOOK_BYTES = (f'''#!/bin/sh
# Arcade Unified Phase 6.5
case "${{1:-}}" in
    start|stop) exec /usr/bin/python3 -I -B '{ROOT}/pi_service.py' "$1" --boot ;;
esac
exit 0
''').encode()


def mount_matches(line, identity, device, mountpoint, source):
    left, right = line.split(' - ', 1)
    fields, fs = left.split(), right.split()
    return (fields[:5] == [identity, fields[1], device, '/', str(mountpoint)]
            and fs[:2] == ['exfat', source]
            and 'rw' in fields[5].split(',') and 'rw' in fs[2].split(','))


def require_mount(path):
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        device = f'{os.major(info.st_dev)}:{os.minor(info.st_dev)}'
        identity = next(line.split()[1] for line in Path(f'/proc/self/fdinfo/{fd}').read_text().splitlines()
                        if line.startswith('mnt_id:'))
        if not any(mount_matches(line, identity, device, SHARE, SOURCE)
                   for line in Path('/proc/self/mountinfo').read_text().splitlines()):
            raise ValueError(f'{path} must be on the expected writable exFAT mount {SOURCE}')
    finally:
        os.close(fd)


def atomic(path, data, *, mode=0o600):
    fd, name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            if mode != 0o600:
                os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_dir(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def control_lock():
    if os.geteuid() != 0:
        raise ValueError('Use the local root operator console')
    RUN.mkdir(mode=0o700, exist_ok=True)
    info = RUN.lstat()
    if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700 or not stat.S_ISDIR(info.st_mode):
        raise ValueError('Unsafe service runtime directory')
    with (RUN / 'control.lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def selection():
    path = ROOT / 'selected.json'
    if not path.exists():
        return [None, None]
    result = json.loads(path.read_text())
    if (not isinstance(result, list) or len(result) != 2
            or any(value is not None and (not isinstance(value, str) or not ID.fullmatch(value))
                   for value in result)):
        raise ValueError('Invalid release selection')
    return result


def release_path(release):
    if not isinstance(release, str) or not ID.fullmatch(release):
        raise ValueError('Select a staged release first')
    path = ROOT / 'releases' / release
    require_mount(path)
    if not (path / 'runtime-files.json').is_file():
        raise ValueError('Release is incomplete')
    return path


def lease_path(service):
    return RUN / (service + '.lock')


def locked(service):
    with lease_path(service).open('ab') as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def proc_start(pid):
    return proc_start_at(Path(f'/proc/{pid}'))


def proc_start_at(entry):
    return (entry / 'stat').read_text().rsplit(')', 1)[1].split()[19]


def legacy_running(service, proc=Path('/proc')):
    names = {'web': ('web/app.py', '_web'), 'lcd': ('supervisor.py', 'monitor.py')}[service]
    for entry in proc.glob('[0-9]*/cmdline'):
        try:
            args = entry.read_bytes().split(b'\0')
            if args and b'python' in Path(os.fsdecode(args[0])).name.encode():
                for arg in map(os.fsdecode, args[1:]):
                    if arg.endswith(names):
                        return True
                    if service == 'web' and arg == 'app.py':
                        if os.readlink(entry.parent / 'cwd').endswith('/web'):
                            return True
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return False


def web_ready():
    try:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((IP, PORT))
    except OSError:
        return 'waiting for LAN address'
    return None


def lcd_ready():
    if not shutil.which('mosquitto_sub', path=ENV['PATH']):
        return 'waiting for mosquitto_sub'
    try:
        with socket.create_connection(('127.0.0.1', 1883), timeout=1):
            return None
    except OSError:
        return 'waiting for local MQTT broker'


def command(service, path):
    source = path / 'arcade-unified'
    if service == 'web':
        return [sys.executable, '-I', '-B', str(ROOT / 'pi_service.py'), '_web', str(path)]
    launch = [sys.executable, '-B', str(source / 'lcd/supervisor.py'),
              '--output', 'usb', '--allow-usb', '--usb-keepalive', '1',
              '--png-path', str(RUN / 'frame.png'), '--health-path', str(RUN / 'monitor.json'),
              '--trace-native-path', str(RUN / 'native-transitions.log'),
              '--menu-context', str(RUN / f'menu-{path.name}.json'),
              '--theme-cache', str(path / 'theme-cache'), '--lcd-qr-config', str(path / 'lcd-qr.json')]
    art = source / 'lcd/media/collections/allgames.png'
    if art.is_file():
        launch.extend(('--all-games-art', str(art)))
    return launch


def status(service, state):
    atomic(RUN / (service + '.status'), (state + '\n').encode())


def log(service, data):
    path = RUN / (service + '.log')
    with path.open('ab') as stream:
        if stream.tell() + len(data) > LOG_CAP:
            os.replace(path, path.with_suffix('.log.1'))
        else:
            stream.write(data)
            return
    path.write_bytes(data)


def terminate_group(child):
    # The leader remains unreaped until the group has been signaled.
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
            break
        time.sleep(.1)
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait()


def supervise(service, path):
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    atomic(RUN / (service + '.pid'), f'{os.getpid()} {proc_start(os.getpid())}\n'.encode())
    delay = 1
    while not stopping:
        start = time.monotonic()
        try:
            require_mount(path)
            wait = (web_ready if service == 'web' else lcd_ready)()
            if wait:
                status(service, wait)
            elif legacy_running(service):
                status(service, 'waiting for existing component to exit')
            else:
                status(service, f'running {path.name}')
                env = dict(ENV)
                if service == 'lcd':
                    env['PYTHONPATH'] = str(path / 'pyusb')
                with subprocess.Popen(command(service, path), cwd=path, env=env, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      start_new_session=True) as child, selectors.DefaultSelector() as reader:
                    try:
                        reader.register(child.stdout, selectors.EVENT_READ)
                        while not stopping:
                            if reader.select(.2):
                                data = os.read(child.stdout.fileno(), 8192)
                                if data:
                                    log(service, data)
                                else:
                                    reader.unregister(child.stdout)
                            if os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                                break
                    finally:
                        terminate_group(child)
                    log(service, f'\nProcess exited with status {child.returncode}\n'.encode())
        except (OSError, ValueError) as error:
            status(service, 'waiting after startup error')
            log(service, f'{error}\n'.encode(errors='replace'))
        if stopping:
            break
        if time.monotonic() - start >= 60:
            delay = 1
        deadline = time.monotonic() + delay
        while not stopping and time.monotonic() < deadline:
            time.sleep(.2)
        delay = min(delay * 2, 30)
    status(service, 'stopped')


def start(service, path):
    with lease_path(service).open('ab') as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        (RUN / (service + '.pid')).unlink(missing_ok=True)
        status(service, 'starting')
        subprocess.Popen([sys.executable, '-I', '-B', str(ROOT / 'pi_service.py'),
                          '_worker', service, str(path), str(lease.fileno())],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         cwd='/', env=ENV, start_new_session=True, pass_fds=(lease.fileno(),))


def stop(service):
    deadline = time.monotonic() + 15
    signaled = False
    while locked(service) and time.monotonic() < deadline:
        if not signaled:
            try:
                pid, stamp = (RUN / (service + '.pid')).read_text().split()
                fd = os.pidfd_open(int(pid))
                try:
                    if proc_start(pid) == stamp:
                        signal.pidfd_send_signal(fd, signal.SIGTERM)
                        signaled = True
                finally:
                    os.close(fd)
            except (FileNotFoundError, ProcessLookupError):
                pass
        time.sleep(.1)
    if locked(service):
        raise ValueError(f'{service} did not stop; inspect {RUN} before retrying')


def stop_services(services):
    failures = []
    for service in services:
        try:
            stop(service)
        except (ValueError, OSError) as error:
            failures.append(str(error))
    if failures:
        raise ValueError('; '.join(failures))


def update_identity():
    import grp
    import pwd

    try:
        info = UPDATE_IDENTITY.lstat()
    except FileNotFoundError:
        return False
    require_private_directory(UPDATE_WORKER, 0o755)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != 0o644 or info.st_size != 0
            or any(entry.pw_uid == UPDATE_UID or entry.pw_gid == UPDATE_GID for entry in pwd.getpwall())
            or any(entry.gr_gid == UPDATE_GID for entry in grp.getgrall())):
        raise ValueError('Expected a protected opt-in and unused dedicated numeric web UID/GID')
    return True


def drop_web_privileges():
    import pwd

    try:
        dedicated = update_identity()
    except (OSError, ValueError) as error:
        print(f'Browser updates unavailable: {error}', file=sys.stderr)
        dedicated = False
    account = pwd.getpwnam('nobody') if not dedicated else None
    uid, gid = (UPDATE_UID, UPDATE_GID) if dedicated else (account.pw_uid, account.pw_gid)
    if not uid or not gid:
        raise ValueError('nobody must have non-root UID and GID')
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), 'Cannot set no_new_privs')
    os.setgroups([])
    os.setresgid(gid, gid, gid)
    os.setresuid(uid, uid, uid)
    credentials = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines()
                       if ':' in line)
    if any(int(credentials[field], 16) for field in ('CapInh', 'CapPrm', 'CapEff', 'CapAmb')):
        raise ValueError('Web capability drop failed')
    return dedicated


def web(path):
    source = path / 'arcade-unified'
    sys.path.insert(0, str(source / 'web'))
    import app
    server = app.Server

    def unprivileged_server(*args, **kwargs):
        dedicated = drop_web_privileges()
        listener = server(*args, **kwargs)
        notes = current_release_notes(path)
        def updates():
            view = update_view(path.name, notes)
            if PERSISTENT_ACTIVE.is_file():
                view['operatorUrl'] = f'https://{IP}:{PERSISTENT_PORT}/'
            return view

        listener.application_updates = updates
        if dedicated:
            listener.application_update_client = UpdateClient()
            listener.application_update_tunnel = (IP, f'127.0.0.1:{PORT}')
        return listener

    app.Server = unprivileged_server
    sys.argv = ['app.py', '--database', str(source / 'lcd/controls.sqlite'),
                '--state-dir', str(STATE), '--trusted-share', str(SHARE), SOURCE,
                '--lan-address', IP, '--port', str(PORT), '--installed-cache-only']
    app.main()


def update_directory():
    info = UPDATE_STATUS.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != UPDATE_OWNER
            or stat.S_IMODE(info.st_mode) != 0o755):
        raise ValueError('Unsafe update status directory')
    return UPDATE_STATUS


def valid_receipt(receipt):
    return (isinstance(receipt, dict)
            and set(receipt) == {'current', 'target', 'notes', 'inventory', 'phase'}
            and all(isinstance(receipt[key], str) for key in receipt)
            and all(ID.fullmatch(receipt[key]) for key in ('current', 'target'))
            and receipt['current'] != receipt['target']
            and SHA.fullmatch(receipt['inventory'])
            and 0 < len(receipt['notes']) <= 4096 and receipt['phase'] in UPDATE_PHASES)


def publish_update(receipt):
    if not valid_receipt(receipt):
        raise ValueError('Invalid local verification receipt')
    try:
        UPDATE_STATUS.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        UPDATE_STATUS.chmod(0o755)
    directory = update_directory()
    atomic(directory / 'status.json', json.dumps(receipt).encode(), mode=0o644)


def report_update(receipt, phase):
    try:
        publish_update(dict(receipt, phase=phase))
    except (OSError, ValueError) as error:
        print(f'Update status unavailable: {error}', file=sys.stderr)


def read_update():
    try:
        path = update_directory() / 'status.json'
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != UPDATE_OWNER
                or stat.S_IMODE(info.st_mode) != 0o644 or info.st_size > 32768):
            return None
        receipt = json.loads(path.read_bytes())
        return receipt if valid_receipt(receipt) else None
    except (OSError, ValueError, RecursionError):
        return None


def current_release_notes(path):
    try:
        fd = os.open(path / RELEASE_NOTES, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if stat.S_ISREG(info.st_mode) and 0 < info.st_size <= 4096:
                data = stream.read(4097)
                if len(data) <= 4096:
                    return data.decode('utf-8')
    except (OSError, UnicodeError):
        pass
    return ''


def update_view(current, notes=''):
    receipt = read_update()
    view = {'current': current, 'staged': None, 'notes': notes, 'status': 'idle'}
    if receipt and current in (receipt['current'], receipt['target']):
        phase = receipt['phase']
        if phase == 'staged' and current != receipt['current']:
            return view
        view.update(status=phase, notes=receipt['notes'] if phase != 'restored' else notes,
                    staged=receipt['target'] if phase == 'staged' else None)
    return view


def require_private_directory(path, mode):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != mode):
        raise ValueError(f'Unsafe worker directory: {path}')


def peer_uid(connection):
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
    return struct.unpack('3i', credentials)[1]


class UpdateClient:
    def __init__(self):
        self.attempts = deque()
        self.lock = Lock()

    def admit(self):
        with self.lock:
            now = time.monotonic()
            while self.attempts and self.attempts[0] <= now - 60:
                self.attempts.popleft()
            if len(self.attempts) >= ARM_ATTEMPTS:
                return False
            self.attempts.append(now)
            return True

    def exchange(self, request):
        try:
            require_private_directory(UPDATE_WORKER, 0o755)
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as connection:
                connection.settimeout(1)
                connection.connect(str(UPDATE_SOCKET))
                if peer_uid(connection) != 0:
                    return {}
                connection.sendall(request)
                return json.loads(connection.recv(256))
        except (OSError, ValueError, RecursionError):
            return {}

    def status(self):
        return self.exchange(b'status').get('armed')

    def submit(self, action, code):
        if not isinstance(action, str) or action not in UPDATE_ACTIONS or (
                not isinstance(code, str) or not UPDATE_CODE.fullmatch(code)):
            return 400, 'body'
        result = self.exchange(f'{action} {code}'.encode()).get('result')
        return {'accepted': (202, 'accepted'), 'authentication': (401, 'authentication'),
                'rate-limit': (429, 'rate-limit')}.get(result, (503, 'worker-unavailable'))


class UpdateArm:
    def __init__(self, uid, action, current, target):
        self.uid = uid
        self.details = {'action': action, 'current': current, 'target': target}
        self.code = secrets.token_hex(16)
        self.expected = f'{action} {self.code}'.encode()
        self.deadline = time.monotonic() + ARM_SECONDS
        self.remaining = ARM_ATTEMPTS
        self.used = False

    def request(self, uid, packet):
        if uid != self.uid or self.used or time.monotonic() >= self.deadline:
            return {}
        if packet == b'status':
            return {'armed': self.details} if self.remaining else {}
        if not self.remaining:
            return {'result': 'rate-limit'}
        self.remaining -= 1
        if not hmac.compare_digest(packet, self.expected):
            return {'result': 'authentication'}
        self.used = True
        return {'result': 'accepted'}


@contextmanager
def worker_lock():
    with (UPDATE_PRIVATE / 'worker.lock').open('ab') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('An update worker is already active') from None
        yield


def await_browser(arm):
    # Only root can create entries here. Remove a stale socket from an interrupted arm.
    UPDATE_SOCKET.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(str(UPDATE_SOCKET))
        try:
            os.chown(UPDATE_SOCKET, 0, UPDATE_GID)
            UPDATE_SOCKET.chmod(0o660)
            listener.listen(4)
            print(f'Browser {arm.details["action"]} code (one use, {ARM_SECONDS} seconds): {arm.code}', flush=True)
            while not arm.used and arm.remaining and (left := arm.deadline - time.monotonic()) > 0:
                listener.settimeout(left)
                try:
                    connection, _ = listener.accept()
                except TimeoutError:
                    break
                with connection:
                    try:
                        uid = peer_uid(connection)
                        if uid != arm.uid:
                            continue
                        connection.settimeout(min(left, 0.5))
                        packet = connection.recv(128)
                        response = arm.request(uid, packet)
                        connection.sendall(json.dumps(response).encode())
                    except OSError:
                        # Losing the acknowledgement must never authorize a second request.
                        continue
        finally:
            UPDATE_SOCKET.unlink(missing_ok=True)
    if not arm.used:
        raise ValueError('Browser authorization expired or attempts were exhausted')


def verified_runtime(path, pin):
    inventory_path = path / 'runtime-files.json'
    if not SHA.fullmatch(pin) or file_sha(inventory_path) != pin:
        raise ValueError('Runtime inventory differs from the independently recorded digest')
    inventory = json.loads(inventory_path.read_bytes())
    if inventory['schema'] != 'arcade-phase65-runtime-files-v1':
        raise ValueError('Unexpected runtime inventory schema')
    verify_membership(path, inventory['files'])
    verify_runtime_files(path, inventory['files'])
    return inventory


def browser_plan(action, target, current_pin, target_pin):
    # The caller holds the manager control lock for both plan validation and switch.
    upgrade_boot_contract()
    require_mount(STATE)
    for name in ('catalog.key', 'trusted-share-v1'):
        file_sha(STATE / name)
    file_sha(ROOT / 'selected.json')
    record = read_upgrade()
    prior = selection()
    manager = file_sha(Path(__file__))
    if (not record or 'receipt' not in record or prior != upgrade_selection(record)
            or manager != record['new_manager'] or file_sha(ROOT / 'pi_service.py') != manager
            or not locked('web')):
        raise ValueError('Expected the paired managed release and a running web lease')

    if record['receipt']['inventory'] != current_pin:
        raise ValueError('Current inventory pin differs from the paired upgrade record')
    verified_runtime(release_path(prior[0]), current_pin)
    if action == 'rollback':
        if target != record['prior'][0] or target_pin != record['prior_inventory']:
            raise ValueError('Rollback must match the independently pinned prior pair')
        pair = recovery_pair(record)
        return prior[0], (record, pair)

    receipt = read_update()
    if (record['phase'] != 'committed' or not receipt or receipt['phase'] != 'staged'
            or (receipt['current'], receipt['target'], receipt['inventory']) != (prior[0], target, target_pin)):
        raise ValueError('Expected a confirmed release and the exact boot-local verified stage')
    destination = release_path(target)
    inventory = verified_runtime(destination, target_pin)
    if inventory['files']['pi_service.py']['sha256'] != manager:
        raise ValueError('Browser updates require the exact same manager')
    trial = {'phase': 'pending', 'prior': prior, 'target': target, 'new_manager': manager,
             'running': [name for name in SERVICES if locked(name)], 'prior_manager': manager,
             'parent': record, 'prior_inventory': current_pin, 'receipt': receipt}
    validate_upgrade(trial)
    return prior[0], (trial, destination)


def run_browser_update(action, target, current_pin, target_pin):
    if os.geteuid() != 0 or not sys.stdin.isatty():
        raise ValueError('A local root operator terminal is required')
    require_private_directory(UPDATE_WORKER, 0o755)
    require_private_directory(UPDATE_PRIVATE, 0o700)
    script = Path(__file__)
    if script != UPDATE_PRIVATE / 'pi_service.py':
        raise ValueError('Run the independently verified private manager copy')
    info = script.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError('Unsafe private manager copy')
    if not update_identity():
        raise ValueError('Enable the boot-local dedicated web identity first')
    if action not in UPDATE_ACTIONS or not ID.fullmatch(target) or not all(
            SHA.fullmatch(pin) for pin in (current_pin, target_pin)):
        raise ValueError('Invalid operation, release or inventory pin')

    with worker_lock():
        with control_lock():
            current, _ = browser_plan(action, target, current_pin, target_pin)
        arm = UpdateArm(UPDATE_UID, action, current, target)
        await_browser(arm)
        print('Browser authorized. Rechecking both release pairs before the quiet-menu prompt.', flush=True)
        with control_lock():
            current_after, plan = browser_plan(action, target, current_pin, target_pin)
            if current_after != current:
                raise ValueError('Selected release changed while the browser request was armed')
            confirm_quiet(action, target, deadline=time.monotonic() + ARM_SECONDS)
            if action == 'install':
                trial, destination = plan
                switch_upgrade(trial, destination, script.read_bytes())
            else:
                record, pair = plan
                write_upgrade(dict(record, phase='pending'))
                report_update(record['receipt'], 'switching')
                recover_upgrade(record, restart=True, pair=pair)


def confirm_quiet(action, target, *, deadline=None):
    if not sys.stdin.isatty() or os.geteuid() != 0:
        raise ValueError('A local root operator terminal is required')
    phrase = f'{action} {target} in quiet menu'
    try:
        prompt = f'Confirm fresh quiet menu, with no games, navigation, scraping or native updates. Type "{phrase}": '
        if deadline is None:
            answer = input(prompt)
        else:
            with selectors.DefaultSelector() as terminal:
                terminal.register(sys.stdin, selectors.EVENT_READ)
                print(prompt, end='', flush=True)
                if not terminal.select(max(0, deadline - time.monotonic())):
                    raise ValueError('Quiet confirmation window expired')
                answer = sys.stdin.readline().removesuffix('\n')
    except EOFError:
        answer = ''
    if answer != phrase or (deadline is not None and time.monotonic() >= deadline):
        raise ValueError('Quiet menu was not confirmed')

UPGRADE_FILE = 'upgrade-907-to-921.json'
OLD_MANAGER_SHA = '76ba34cff75b4997925d82a0a984e5909c030bb2fe498fe9fca8d1d821eaa956'
NATIVE_HOOK_CALL = rb'bash\s+/recalbox/share/system/custom\.sh\s+["\x27]?\$1'


def file_sha(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f'Expected regular file: {path}')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()



def verify_runtime_files(root, files):
    from pathlib import PurePosixPath

    for name, record in files.items():
        relative = PurePosixPath(name)
        if relative.is_absolute() or relative.as_posix() != name or '..' in relative.parts:
            raise ValueError(f'Invalid inventory path: {name}')
        path = root / relative
        if (any((root / parent).is_symlink() for parent in relative.parents)
                or file_sha(path) != record['sha256'] or path.stat().st_size != record['size']):
            raise ValueError(f'Runtime file differs from inventory: {name}')


def verify_membership(root, files):
    actual = {path.relative_to(root).as_posix() for path in root.rglob('*')
              if path.is_symlink() or not path.is_dir()}
    expected = {*files, 'runtime-files.json'}
    # The LCD supervisor opens this empty file in append mode to hold flock.
    # Do not remove or replace its inode while the supervisor is running.
    name = 'arcade-unified/lcd/supervisor.lock'
    lock = root / name
    if name not in expected and os.path.lexists(lock):
        info = lock.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size != 0
                or info.st_nlink != 1 or any(parent.is_symlink() for parent in
                                             (lock.parent, lock.parent.parent))):
            raise ValueError('Unexpected LCD supervisor lock type or contents')
        actual.discard(name)
    if actual != expected:
        raise ValueError('Release contains unexpected or missing files')

def upgrade_boot_contract():
    require_mount(ROOT)
    approval = ROOT / 'boot-accepted'
    if (HOOK.is_symlink() or HOOK.read_bytes() != HOOK_BYTES
            or approval.is_symlink() or approval.read_text().strip() != TRUST
            or not re.search(NATIVE_HOOK_CALL, NATIVE_HOOK.read_bytes())):
        raise ValueError('Expected existing Phase 6.5 hook and recorded trust acceptance')


def write_upgrade(record):
    atomic(ROOT / UPGRADE_FILE, json.dumps(record).encode())


def read_upgrade():
    path = ROOT / UPGRADE_FILE
    if not os.path.lexists(path):
        return None
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('Invalid manager upgrade record file')
    record = json.loads(path.read_text())
    validate_upgrade(record)
    return record


def upgrade_selection(record):
    return [record.get('target', '921'), record['prior'][0]]


def validate_upgrade(record, depth=0):
    if not isinstance(record, dict) or depth >= 16:
        raise ValueError('Invalid manager upgrade record')
    target = record.get('target', '921')
    modern = 'target' in record
    prior, running, manager = (record.get(key) for key in ('prior', 'running', 'new_manager'))
    if (record.get('phase') not in ('pending', 'committed')
            or not isinstance(target, str) or not ID.fullmatch(target)
            or not isinstance(prior, list) or len(prior) != 2
            or not isinstance(prior[0], str) or not ID.fullmatch(prior[0])
            or target in prior
            or (not modern and prior[0] != '907')
            or (prior[1] is not None and (not isinstance(prior[1], str) or not ID.fullmatch(prior[1])))
            or not isinstance(running, list) or not all(name in SERVICES for name in running)
            or not isinstance(manager, str) or not re.fullmatch('[a-f0-9]{64}', manager)):
        raise ValueError('Invalid manager upgrade record')
    if modern:
        parent = record.get('parent')
        receipt = record.get('receipt')
        old_manager, inventory = record.get('prior_manager'), record.get('prior_inventory')
        if (not all(isinstance(value, str) and SHA.fullmatch(value)
                    for value in (old_manager, inventory))
                or not valid_receipt(receipt)
                or receipt['phase'] != 'staged'
                or [receipt['target'], receipt['current']] != upgrade_selection(record)):
            raise ValueError('Invalid paired update record')
        if prior[0] == '907':
            if parent is not None or old_manager != OLD_MANAGER_SHA:
                raise ValueError('Invalid original 907 recovery record')
        else:
            validate_upgrade(parent, depth + 1)
            if (parent['phase'] != 'committed' or upgrade_selection(parent) != prior
                    or parent['new_manager'] != old_manager or manager != old_manager):
                raise ValueError('Invalid parent recovery record')


def recovery_pair(record):
    upgrade_boot_contract()
    prior = release_path(record['prior'][0])
    old_manager = record.get('prior_manager', OLD_MANAGER_SHA)
    if 'prior_inventory' in record:
        inventory_path = prior / 'runtime-files.json'
        if file_sha(inventory_path) != record['prior_inventory']:
            raise ValueError('Rollback inventory checksum mismatch')
        inventory = json.loads(inventory_path.read_bytes())
        verify_membership(prior, inventory['files'])
        verify_runtime_files(prior, inventory['files'])
    backup = prior / 'pi_service.py'
    installed = ROOT / 'pi_service.py'
    if not stat.S_ISREG(backup.lstat().st_mode):
        raise ValueError('907 rollback manager must be a regular file')
    manager_bytes = backup.read_bytes()
    if hashlib.sha256(manager_bytes).hexdigest() != old_manager:
        raise ValueError('Rollback manager hash mismatch')
    if file_sha(installed) not in (old_manager, record['new_manager']):
        raise ValueError('Unexpected installed manager during recovery')
    if selection() not in (record['prior'], upgrade_selection(record)):
        raise ValueError('Unexpected release selection during recovery')
    return prior, installed, manager_bytes


def recover_upgrade(record, restart, *, pair=None):
    prior, installed, manager_bytes = pair if pair is not None else recovery_pair(record)
    stop_services(SERVICES)
    atomic(ROOT / 'selected.json', json.dumps(record['prior']).encode())
    atomic(installed, manager_bytes)
    if restart:
        for name in record['running']:
            start(name, prior)
    parent = record.get('parent')
    if parent is None:
        (ROOT / UPGRADE_FILE).unlink()
        sync_dir(ROOT)
    else:
        write_upgrade(parent)
    if 'receipt' in record:
        report_update(record['receipt'], 'restored')


def switch_upgrade(trial, destination, manager_bytes, *, before_recovery=None):
    installed = ROOT / 'pi_service.py'
    receipt = trial.get('receipt')
    if hashlib.sha256(manager_bytes).hexdigest() != trial['new_manager']:
        raise ValueError('Kit manager changed after verification')
    write_upgrade(trial)
    try:
        if receipt:
            report_update(receipt, 'switching')
        stop_services(SERVICES)
        atomic(installed, manager_bytes)
        atomic(ROOT / 'selected.json', json.dumps(upgrade_selection(trial)).encode())
        for name in trial['running']:
            start(name, destination)
        if receipt:
            report_update(receipt, 'trial')
    except (Exception, KeyboardInterrupt):
        if before_recovery is not None:
            before_recovery()
        recover_upgrade(trial, restart=True)
        raise



class UpdateMount(NamedTuple):
    identity: str
    device: str
    root: Path
    point: Path
    options: list
    filesystem: str
    source: str
    super_options: list


def update_mounts(payload):
    def path(value):
        return Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value))

    mounts = []
    for line in payload.splitlines():
        left, right = line.split(' - ', 1)
        fields, fs = left.split(), right.split()
        mounts.append(UpdateMount(fields[0], fields[2], path(fields[3]), path(fields[4]),
                                  fields[5].split(','), fs[0], fs[1], fs[2].split(',')))
    return mounts


def overlaps(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def no_symlink_path(path):
    if not path.is_absolute() or '..' in path.parts or path.anchor != '/':
        raise ValueError(f'Unsafe path: {path}')
    for part in (*reversed(path.parents), path):
        try:
            if stat.S_ISLNK(part.lstat().st_mode):
                raise ValueError(f'Symlink in path: {part}')
        except FileNotFoundError:
            break
    return path


def exact_update_mount(path, mounts, filesystem, source=None):
    matches = [mount for mount in mounts if mount.point == path]
    if len(matches) != 1:
        raise ValueError(f'Expected one exact mount at {path}')
    mount, = matches
    no_symlink_path(path)
    with update_directory_fd(path) as fd:
        info = os.fstat(fd)
        device = f'{os.major(info.st_dev)}:{os.minor(info.st_dev)}'
        fields = Path(f'/proc/self/fdinfo/{fd}').read_text().splitlines()
        identity = next((line.split()[1] for line in fields if line.startswith('mnt_id:')), None)
    if (mount.identity != identity or mount.device != device or mount.root != Path('/')
            or mount.filesystem != filesystem or (source is not None and mount.source != source)
            or 'rw' not in mount.options or 'rw' not in mount.super_options
            or (info.st_uid, info.st_gid) != (0, 0)):
        raise ValueError(f'Unexpected mount or ownership at {path}')
    return mount, stat.S_IMODE(info.st_mode)


@contextmanager
def update_directory_fd(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def require_unaliased(path, primary, mounts):
    root = primary.root / path.relative_to(primary.point)
    for mount in mounts:
        if mount != primary and (mount.point.is_relative_to(path)
                                 or (mount.device == primary.device and overlaps(root, mount.root))):
            raise ValueError(f'Updater storage is mounted or aliased at {mount.point}')


def smb_sections(payload):
    sections = {}
    for line in payload.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('[') and line.endswith(']'):
            name = line[1:-1].casefold()
            if name in sections:
                raise ValueError('Duplicate effective Samba section')
            params = sections[name] = {}
        elif '=' in line and sections:
            key, value = line.split('=', 1)
            params[key.strip().casefold()] = value.strip()
        else:
            raise ValueError('Unrecognized effective Samba configuration')
    return sections


def smb_exports(payload, homes):
    sections = smb_sections(payload)
    defaults = sections.pop('global', {})
    if (defaults.get('config backend') != 'file' or defaults.get('registry shares') != 'No'
            or defaults.get('allow insecure wide links') != 'No'
            or defaults.get('wide links') != 'No' or defaults.get('root directory', '')):
        raise ValueError('Cannot establish filesystem-only Samba exports')
    if defaults.get('usershare max shares') != '0':
        usershares = no_symlink_path(Path(defaults.get('usershare path', '')))
        if usershares.exists() and any(usershares.iterdir()):
            raise ValueError('Samba usershares require separate export review')
    for name, values in sections.items():
        effective = dict(defaults, **values)
        if effective.get('available', '').casefold() == 'no':
            continue
        if (effective.get('wide links') != 'No' or effective.get('msdfs root') != 'No'
                or effective.get('vfs objects') != '' or effective.get('msdfs proxy', '')
                or effective.get('root preexec', '')):
            raise ValueError(f'Cannot establish filesystem boundaries for Samba share [{name}]')
        path = effective.get('path', '')
        if name == 'homes' and path in ('', '%H'):
            yield from (no_symlink_path(Path(home)) for home in homes)
        elif not path or '%' in path:
            raise ValueError(f'Unresolved Samba path in [{name}]')
        else:
            yield no_symlink_path(Path(path))


def authenticated_smb_homes(payload):
    """Narrow homes only for the reviewed local, non-guest passdb contract."""
    sections = smb_sections(payload)
    defaults = sections.get('global', {})
    if 'homes' not in sections:
        return []
    effective = dict(defaults, **sections['homes'])
    if not (defaults.get('server role', '').casefold() in ('standalone server', 'auto')
            and defaults.get('domain master', 'Auto').casefold() in ('auto', 'no', 'yes')
            and defaults.get('security', '').casefold() in ('auto', 'user')
            and defaults.get('passdb backend') == 'tdbsam'
            and defaults.get('domain logons', 'No') == 'No'
            and not any(defaults.get(key, '') for key in ('username map', 'username map script', 'auth methods'))
            and effective.get('valid users') == '%S'
            and effective.get('guest ok') == 'No'
            and effective.get('guest only') == 'No'
            and not effective.get('force user', '')):
        return [item.pw_dir for item in pwd.getpwall()]
    listing = subprocess.run(['pdbedit', '-L'], env=ENV, stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, check=True, timeout=10)
    homes = []
    seen = set()
    for line in listing.stdout.splitlines():
        fields = line.split(':', 2)
        if (len(fields) != 3 or not fields[0] or not fields[1].isascii()
                or not fields[1].isdigit() or fields[0].casefold() in seen):
            raise ValueError('Unrecognized local Samba account listing')
        seen.add(fields[0].casefold())
        try:
            user = pwd.getpwnam(fields[0])
        except KeyError as error:
            raise ValueError('Samba account lacks local identity') from error
        if user.pw_uid != int(fields[1]):
            raise ValueError('Samba account UID differs from local identity')
        homes.append(user.pw_dir)
    return homes


def check_smb_includes(path, ancestors=()):
    no_symlink_path(path)
    if path in ancestors or len(ancestors) >= 8:
        raise ValueError('Recursive Samba includes')
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError(f'Unsafe Samba configuration file: {path}')
    # Samba supports continuations. Inspect the configured include targets as
    # well as testparm's final service table, which only displays the last include.
    for line in path.read_text().replace('\\\n', '').splitlines():
        key, sep, value = line.partition('=')
        if not sep or key.strip().casefold() != 'include':
            continue
        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        include = no_symlink_path(Path(value))
        if '%' in value or not (include.is_file() or include == SMB_DYNAMIC and not include.exists()):
            raise ValueError(f'Unresolved Samba include: {value}')
        if include.is_file():
            check_smb_includes(include, (*ancestors, path))


def require_update_capacity(path, required, floor):
    usage = os.statvfs(path)
    if usage.f_bavail * usage.f_frsize < required + floor or (
            usage.f_files and usage.f_favail < 32):
        raise ValueError(f'Insufficient free space or inodes at {path}')


def require_update_storage():
    mounts = update_mounts(Path('/proc/self/mountinfo').read_text())
    overlay, mode = exact_update_mount(PERSISTENT_ROOT.parent, mounts, 'ext4', '/dev/mmcblk0p3')
    if mode != 0o1777:
        raise ValueError('Expected root-owned sticky /overlay')
    scratch, mode = exact_update_mount(PERSISTENT_SCRATCH.parent, mounts, 'tmpfs')
    if mode & 0o022 and not mode & stat.S_ISVTX:
        raise ValueError('Unsafe /run permissions')
    for path, mount in ((PERSISTENT_ROOT, overlay), (PERSISTENT_SCRATCH, scratch)):
        require_unaliased(path, mount, mounts)
        no_symlink_path(path)
        if path.exists():
            require_private_directory(path, 0o700)
            if path.stat().st_gid != 0:
                raise ValueError(f'Unsafe updater group at {path}')
    check_smb_includes(SMB_CONFIG)
    no_symlink_path(SMB_DYNAMIC)
    if SMB_DYNAMIC.exists():
        if not SMB_DYNAMIC.is_file():
            raise ValueError('Unsafe dynamic Samba include')
        check_smb_includes(SMB_DYNAMIC)
    check = subprocess.run(['testparm', '-sv', str(SMB_CONFIG)], env=ENV,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           check=True, timeout=10)
    for path in smb_exports(check.stdout, authenticated_smb_homes(check.stdout)):
        if any(overlaps(path, target) for target in (PERSISTENT_ROOT, PERSISTENT_SCRATCH)):
            raise ValueError(f'Samba exports updater storage through {path}')
    require_update_capacity(PERSISTENT_ROOT.parent, OVERLAY_RESERVE, OVERLAY_FLOOR)


def start_persistent_updates():
    # Only the separately provisioned protected copy can open the control origin.
    try:
        no_symlink_path(PERSISTENT_SCRIPT)
        if not PERSISTENT_SCRIPT.exists():
            return
        require_update_storage()
        for name in (PERSISTENT_SCRIPT.name, 'pi_service.py', 'install_pi.py', 'build_release.py'):
            info = (PERSISTENT_SCRIPT.parent / name).lstat()
            if (not stat.S_ISREG(info.st_mode) or (info.st_uid, info.st_gid, info.st_nlink) != (0, 0, 1)
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError(f'Unsafe protected updater code: {name}')
        atomic(PERSISTENT_ENABLE, b'')
        subprocess.Popen([sys.executable, '-IB', str(PERSISTENT_SCRIPT)],
                         stdin=subprocess.DEVNULL, cwd='/', env=ENV, start_new_session=True)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'Persistent updates unavailable: {error}', file=sys.stderr)


def main():
    if sys.argv[1:] == ['check-updater-storage']:
        if os.geteuid() != 0:
            raise ValueError('Use the local root operator console')
        try:
            require_update_storage()
        except subprocess.SubprocessError as error:
            raise ValueError(f'Effective Samba configuration check failed: {error}') from error
        print('Updater mount, effective file exports and overlay headroom passed')
        return
    if len(sys.argv) > 1 and sys.argv[1] == 'browser-update':
        parser = argparse.ArgumentParser(description='Arm a single local browser update')
        parser.add_argument('operation', choices=UPDATE_ACTIONS)
        parser.add_argument('release')
        parser.add_argument('--current-runtime-sha256', required=True)
        parser.add_argument('--target-runtime-sha256', required=True)
        args = parser.parse_args(sys.argv[2:])
        run_browser_update(args.operation, args.release, args.current_runtime_sha256,
                           args.target_runtime_sha256)
        return
    if len(sys.argv) == 5 and sys.argv[1] == '_worker':
        service, path, fd = sys.argv[2:]
        with os.fdopen(int(fd), 'ab'):
            supervise(service, Path(path))
        return
    if len(sys.argv) == 3 and sys.argv[1] == '_web':
        web(Path(sys.argv[2]))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'stop', 'status', 'select', 'rollback',
                                           'enable-boot', 'disable-boot', 'confirm-upgrade', 'restore-907'))
    parser.add_argument('target', nargs='?')
    parser.add_argument('--accept-share-root')
    parser.add_argument('--boot', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    target = args.target
    services = SERVICES if target is None else (target,)
    if (args.action == 'select' and target is None
            or args.action in ('start', 'stop', 'status') and not set(services) <= set(SERVICES)
            or args.action in ('rollback', 'enable-boot', 'disable-boot', 'confirm-upgrade', 'restore-907') and target is not None
            or args.boot and (args.action not in ('start', 'stop') or target is not None)):
        parser.error('Invalid action or target')
    with control_lock():
        record = read_upgrade()
        if args.action == 'confirm-upgrade':
            upgrade_boot_contract()
            if (not record or record['phase'] != 'pending' or selection() != upgrade_selection(record)
                    or file_sha(ROOT / 'pi_service.py') != record['new_manager']
                    or any(not locked(name) for name in record['running'])):
                raise ValueError('No running upgrade trial to confirm')
            write_upgrade(dict(record, phase='committed'))
            if 'receipt' in record:
                report_update(record['receipt'], 'confirmed')
            return
        if record and args.action == 'rollback':
            allowed = [upgrade_selection(record)]
            if record['phase'] == 'pending':
                allowed.append(record['prior'])
            if selection() not in allowed:
                raise ValueError('Unexpected paired selection; inspect local recovery status')
        if args.action == 'restore-907' or (record and args.action == 'rollback'):
            if not record:
                raise ValueError('No recorded manager upgrade')
            if args.action == 'restore-907' and record['prior'][0] != '907':
                raise ValueError('Roll back later releases first to reach the original 907 pair')
            if 'receipt' in record:
                confirm_quiet('verify rollback to', record['prior'][0])
            pair = recovery_pair(record)
            if 'receipt' in record:
                confirm_quiet('restore', record['prior'][0])
            write_upgrade(dict(record, phase='pending'))
            recover_upgrade(record, restart=True, pair=pair)
            return
        if record and record['phase'] == 'pending':
            if args.boot and args.action == 'start':
                recover_upgrade(record, restart=False)
                record = read_upgrade()
            elif args.action not in ('status', 'stop'):
                raise ValueError('Upgrade trial is pending; use confirm-upgrade or rollback')
        if args.action == 'stop':
            if args.boot:
                for marker in (PERSISTENT_ENABLE, PERSISTENT_ACTIVE):
                    if marker.is_file():
                        marker.unlink(missing_ok=True)
            stop_services(services)
            return
        if args.action == 'status':
            for service in services:
                detail = (RUN / (service + '.status')).read_text().strip() if locked(service) else 'stopped'
                print(f'{service}: {detail}')
            print('selected:', selection()[0] or 'none')
            if record:
                print('Application update:', upgrade_selection(record)[0], record['phase'])
            if receipt := read_update():
                print('Local verification:', receipt['target'], receipt['phase'])
            return
        require_mount(ROOT)
        if args.action in ('start', 'enable-boot'):
            authorized = args.accept_share_root
            if args.boot:
                approval = ROOT / 'boot-accepted'
                authorized = approval.read_text().strip() if approval.is_file() else None
            if authorized != TRUST:
                raise ValueError('Explicit acceptance of root execution from the SMB-writable share is required')
        if args.action == 'start':
            if args.boot and selection()[0] is None:
                return
            path = release_path(selection()[0])
            for service in services:
                start(service, path)
            if args.boot:
                start_persistent_updates()
        elif args.action == 'select':
            if record and (target != upgrade_selection(record)[0] or target != selection()[0]):
                raise ValueError('Use a verified update or paired rollback to change this selection')
            release_path(target)
            if target != selection()[0]:
                stop_services(SERVICES)
                atomic(ROOT / 'selected.json', json.dumps([target, selection()[0]]).encode())
        elif args.action == 'rollback':
            active, previous = selection()
            if previous is not None:
                release_path(previous)
            stop_services(SERVICES)
            atomic(ROOT / 'selected.json', json.dumps([previous, active]).encode())
        elif args.action == 'enable-boot':
            release_path(selection()[0])
            if not NATIVE_HOOK.is_file() or not re.search(rb'bash\s+/recalbox/share/system/custom\.sh\s+["\x27]?\$1',
                                                    NATIVE_HOOK.read_bytes()):
                raise ValueError('Expected native S99custom contract is absent')
            if os.path.lexists(HOOK) and (HOOK.is_symlink() or HOOK.read_bytes() != HOOK_BYTES):
                raise ValueError('Existing custom.sh belongs to another owner; leave it intact')
            atomic(ROOT / 'boot-accepted', (TRUST + '\n').encode())
            if not HOOK.exists():
                atomic(HOOK, HOOK_BYTES)
        elif args.action == 'disable-boot':
            if os.path.lexists(HOOK):
                if HOOK.is_symlink() or HOOK.read_bytes() != HOOK_BYTES:
                    raise ValueError('Existing custom.sh belongs to another owner; leave it intact')
                HOOK.unlink()
                sync_dir(HOOK.parent)
            (ROOT / 'boot-accepted').unlink(missing_ok=True)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError) as error:
        sys.exit(str(error))

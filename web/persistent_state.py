"""Persistent state admission for the web app and local provider CLI."""
import fcntl
import hashlib
import os
import re
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

QUEUE = 'document-queue.sqlite'
MARKER = 'trusted-share-v1'
QUEUE_MARKER = 'trusted-queue-v1'
QUEUE_PENDING = 'trusted-queue-pending-v1'
QUEUE_TOKEN_BYTES = 32
WARNING = ('Trusted-share state: SMB guests mapped to root can read or modify state. '
           'This is not an authentication or security boundary against LAN users. '
           'Keep credentials and tokens outside the share.')


def add_arguments(parser):
    parser.add_argument('--state-dir', type=Path, help='State directory (default: web/.state, private)')
    parser.add_argument('--trusted-share', nargs=2, metavar=('MOUNTPOINT', 'SOURCE'),
                        help='Opt in to state on the named local exFAT mount and exact mount source')


def absolute_path(path):
    path = Path(path).expanduser().absolute()
    if '..' in path.parts:
        raise ValueError('State and mount paths cannot contain parent traversal')
    return path


def open_directory(path, *, create=False):
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def mount_id(fd):
    for line in Path(f'/proc/self/fdinfo/{fd}').read_text().splitlines():
        if line.startswith('mnt_id:'):
            return line.split()[1]
    raise ValueError('Cannot identify state mount')


def mount_field(field):
    return re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), field)


def verify_mount(fd, mountpoint, source):
    if not source.startswith('/dev/'):
        raise ValueError('Trusted-share source must identify the local /dev mount source')
    identity = mount_id(fd)
    info = os.fstat(fd)
    device = f'{os.major(info.st_dev)}:{os.minor(info.st_dev)}'
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        fields = line.split()
        if fields[0] != identity:
            continue
        end = fields.index('-')
        if (fields[2] == device and fields[3] == '/'
                and mount_field(fields[4]) == str(mountpoint)
                and fields[end + 1] == 'exfat' and mount_field(fields[end + 2]) == source
                and 'rw' in fields[5].split(',') and 'rw' in fields[end + 3].split(',')):
            return
        break
    raise ValueError('Trusted-share requires the expected writable local exFAT mount')


class State:
    def __init__(self, path, trusted_share=None):
        self.path = absolute_path(path)
        self.trusted = trusted_share is not None
        if self.trusted:
            mount, source = trusted_share
            self.mount = absolute_path(mount)
            self.source = source
            if self.mount not in self.path.parents:
                raise ValueError('Trusted state directory must be below the expected mountpoint')
        try:
            self.fd = open_directory(self.path, create=not self.trusted)
        except OSError as error:
            raise ValueError('State directory must be accessible without symlinks and match the selected private or trusted mode') from error
        try:
            self.check_directory()
            if not self.trusted and self.exists(MARKER):
                raise ValueError('Trusted-share state requires explicit trusted-share mode')
        except BaseException:
            self.close()
            raise

    def close(self):
        os.close(self.fd)

    def check_directory(self):
        info = os.fstat(self.fd)
        expected = 0o755 if self.trusted else 0o700
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != expected:
            mode = 'trusted-share (0755)' if self.trusted else 'private (0700)'
            raise ValueError(f'State directory must be service-owned and {mode}')
        if self.trusted:
            verify_mount(self.fd, self.mount, self.source)
            current = open_directory(self.path)
            try:
                observed = os.fstat(current)
                if ((observed.st_dev, observed.st_ino) != (info.st_dev, info.st_ino)
                        or mount_id(current) != mount_id(self.fd)):
                    raise ValueError('Trusted state directory was replaced')
            finally:
                os.close(current)
        return info

    @property
    def queue_path(self):
        return self.path / QUEUE

    def exists(self, name):
        try:
            os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True

    def check_file(self, info, name):
        directory = os.fstat(self.fd)
        mode = 0o644 if self.trusted else 0o600
        # B156's private key can still have its temporary hard link at this point.
        links = (1, 2) if not self.trusted and name == 'catalog.key' else (1,)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != directory.st_uid
                or info.st_dev != directory.st_dev or info.st_nlink not in links
                or stat.S_IMODE(info.st_mode) != mode):
            raise ValueError(f'Invalid state file: {name} (expected service-owned regular {mode:04o} file)')

    def open_file(self, name, flags):
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o644 if self.trusted else 0o600, dir_fd=self.fd)
        try:
            self.check_file(os.fstat(fd), name)
        except BaseException:
            os.close(fd)
            raise
        return fd

    @contextmanager
    def lock(self, name, *, nonblocking=False):
        if self.trusted:
            self.check_directory()
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        with os.fdopen(self.open_file(name, os.O_RDWR | os.O_CREAT), 'rb') as lock:
            fcntl.flock(lock, flags)
            current = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            if not os.path.samestat(current, os.fstat(lock.fileno())):
                raise ValueError(f'State lock was replaced: {name}')
            yield

    def read(self, name, size):
        with os.fdopen(self.open_file(name, os.O_RDONLY), 'rb') as file:
            data = file.read(size + 1)
        if len(data) != size:
            raise ValueError(f'Invalid state file contents: {name}')
        return data

    def publish(self, name, data, *, replace=False):
        candidate = '.state-' + secrets.token_hex(16)
        fd = self.open_file(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            with os.fdopen(fd, 'wb') as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            if self.trusted or replace:
                self.check_directory()
                if self.exists(name) and not replace:
                    raise ValueError(f'State file appeared during initialization: {name}')
                os.replace(candidate, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            else:
                try:
                    os.link(candidate, name, src_dir_fd=self.fd, dst_dir_fd=self.fd,
                            follow_symlinks=False)
                except FileExistsError:
                    pass
                os.unlink(candidate, dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            try:
                os.unlink(candidate, dir_fd=self.fd)
            except FileNotFoundError:
                pass

    def key(self):
        with self.lock('catalog.key.lock'):
            self.check_directory()
            initialized = self.exists(MARKER)
            if initialized and not self.trusted:
                raise ValueError('Trusted-share state requires explicit trusted-share mode')
            if self.trusted and not initialized:
                # Require a fresh directory. Importing a private DB risks exposing old data.
                if set(os.listdir(self.fd)) != {'catalog.key.lock'}:
                    raise ValueError('Uninitialized trusted-share directory is not empty')
            if not self.exists('catalog.key'):
                if initialized:
                    raise ValueError('Trusted-share catalog key is missing; restore the saved state')
                self.publish('catalog.key', secrets.token_bytes(32))
            key = self.read('catalog.key', 32)
            if self.trusted:
                digest = hashlib.sha256(key).hexdigest().encode()
                if initialized:
                    if self.read(MARKER, len(digest)) != digest:
                        raise ValueError('Trusted-share catalog key does not match its saved checksum')
                else:
                    self.publish(MARKER, digest)
            return key

    def check_queue(self):
        self.check_directory()
        if not self.exists(MARKER):
            raise ValueError('Trusted-share state marker is missing')
        for name in (QUEUE, QUEUE + '.lock', QUEUE + '-journal'):
            try:
                info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            self.check_file(info, name)
        if self.exists(QUEUE + '-wal') or self.exists(QUEUE + '-shm'):
            raise ValueError('Trusted-share state requires SQLite rollback journal mode')
        if not self.exists(QUEUE):
            if self.exists(QUEUE_MARKER):
                raise ValueError('Trusted-share queue database is missing; restore the saved state')
            if self.exists(QUEUE + '-journal'):
                raise ValueError('Trusted-share queue journal has no database')

    def check_database(self, pinned, resolved=None):
        self.check_queue()
        expected = os.fstat(pinned)
        self.check_file(expected, QUEUE)
        if mount_id(pinned) != mount_id(self.fd):
            raise ValueError('Trusted-share SQLite database is on a different mount')
        for path in (self.path / QUEUE, resolved):
            if path is None:
                continue
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
            try:
                observed = os.fstat(fd)
                self.check_file(observed, QUEUE)
                if not os.path.samestat(expected, observed) or mount_id(fd) != mount_id(self.fd):
                    raise ValueError('Trusted-share SQLite database was replaced')
            finally:
                os.close(fd)


@contextmanager
def selected_state(args, default):
    if args.trusted_share and args.state_dir is None:
        raise ValueError('Trusted-share mode requires an explicit --state-dir')
    state = State(args.state_dir or default, args.trusted_share)
    try:
        if state.trusted:
            print(WARNING, file=sys.stderr)
            state.key()
        yield state
    finally:
        state.close()


def private_state_dir(path):
    state = State(path)
    try:
        return Path(path).expanduser()
    finally:
        state.close()


def local_key(path):
    state = State(path)
    try:
        return state.key()
    finally:
        state.close()

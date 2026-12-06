"""Incremental inventory over explicitly reviewed, bounded fixture scopes."""
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from native_documents import MAX_RECEIPT_BYTES, receipt_record
from shared_media import DIRECTORY_FLAGS, LIMITS, encode, file_stamp, valid_content

CHUNK = 65_536
MAX_FILE = 64 * 1024 * 1024
MAX_ENTRIES = 16
DIGEST = re.compile(r'[a-f0-9]{64}')


@dataclass(frozen=True)
class NativeFile:
    relative: str
    # A reviewed binding to the exact game/edition/effective core, as applicable.
    approved_digest: str | None = None


@dataclass(frozen=True)
class Scope:
    complete: bool
    target: tuple[str, str]
    files: tuple[NativeFile, ...] = ()
    rom: NativeFile | None = None
    directory: str | None = None
    # Digest of the independent effective emulator/core and edition review.
    runtime_digest: str | None = None


@dataclass(frozen=True)
class Inventory:
    state: str
    digests: frozenset = frozenset()
    receipt: bytes | None = None


class FixtureInventory:
    """Reviewed fixture candidates, with explicit completeness per game and kind.

    The fixture producer supplies all relevant file references, including unreviewed
    candidates. Paths are private and never inferred from titles or basenames.
    """
    def __init__(self, root, scopes):
        self.root = Path(root).absolute()
        self.scopes = scopes

    @staticmethod
    def parts(relative):
        parts = relative.split('/')
        if any(part in ('', '.', '..') for part in parts) or len(parts) > 16:
            raise ValueError('Invalid fixture path')
        return parts

    @contextmanager
    def directory(self, parts):
        fd = os.open('/', DIRECTORY_FLAGS)
        try:
            for part in (*self.root.parts[1:], *parts):
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def open(self, relative):
        *parents, name = self.parts(relative)
        with self.directory(parents) as fd:
            leaf = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                info = os.fstat(leaf)
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_FILE:
                    raise ValueError('Unsupported fixture file')
                with os.fdopen(leaf, 'rb', closefd=False) as stream:
                    yield stream, file_stamp(info)
            finally:
                os.close(leaf)

    def members(self, relative, check):
        with self.directory(self.parts(relative)) as fd, os.scandir(fd) as entries:
            stamp = file_stamp(os.fstat(fd))
            names = set()
            for entry in entries:
                check()
                names.add(relative + '/' + entry.name)
                if len(names) > MAX_ENTRIES:
                    raise ValueError('Fixture scope exceeds entry limit')
            with self.directory(self.parts(relative)) as visible:
                if stamp != file_stamp(os.fstat(visible)):
                    raise OSError('Fixture directory changed during inventory')
            return names

    def hash(self, db, relative, check):
        check()
        with self.open(relative) as (stream, stamp):
            # Including ctime avoids accepting a replacement with restored mtime.
            key = str(self.root / relative)
            stamp_json = json.dumps(stamp)
            cached = db.execute('SELECT digest FROM inventory_hash WHERE path = ? AND stamp = ?',
                                (key, stamp_json)).fetchone()
            if cached:
                digest = cached[0]
            else:
                hasher = hashlib.sha256()
                remaining = stamp[2]
                while remaining:
                    check()
                    chunk = stream.read(min(CHUNK, remaining))
                    if not chunk:
                        raise OSError('File shrank during inventory')
                    hasher.update(chunk)
                    remaining -= len(chunk)
                digest = hasher.hexdigest()
            check()
            if file_stamp(os.fstat(stream.fileno())) != stamp:
                raise OSError('File changed during inventory')
            with self.open(relative) as (_, visible):
                if visible != stamp:
                    raise OSError('File was replaced during inventory')
            if not cached:
                db.execute('INSERT OR REPLACE INTO inventory_hash VALUES (?, ?, ?)',
                           (key, stamp_json, digest))
            return digest, stamp

    def reconcile(self, db, game_id, kind, target, check, *, generation=None):
        check()
        scope = self.scopes.get((game_id, kind))
        if scope is None:
            return Inventory('unknown')
        if scope.complete is not True or scope.target != target or len(scope.files) > MAX_ENTRIES:
            return Inventory('incomplete')
        digests = set()
        uncertain = False
        compatible = set()
        stamps = {}
        receipt = None
        manual = (scope.files[0] if kind == 'manual' and len(scope.files) == 1
                  and isinstance(game_id, str) and re.fullmatch(r'[0-9a-f]{32}', game_id)
                  and isinstance(generation, str) and DIGEST.fullmatch(generation) else None)
        try:
            with self.directory(()) as root:
                os.fstat(root)
            expected = {entry.relative for entry in scope.files}
            if scope.directory is not None and self.members(scope.directory, check) != expected:
                return Inventory('incomplete')
            if kind == 'cheat' and (scope.rom is None or not scope.rom.approved_digest
                                    or not DIGEST.fullmatch(scope.runtime_digest or '')):
                return Inventory('incomplete')
            if scope.rom:
                digest, stamp = self.hash(db, scope.rom.relative, check)
                if digest != scope.rom.approved_digest:
                    return Inventory('incomplete')
                stamps[scope.rom.relative] = stamp
            for entry in scope.files:
                digest, stamp = self.hash(db, entry.relative, check)
                if entry.relative in stamps and stamps[entry.relative] != stamp:
                    return Inventory('incomplete')
                stamps[entry.relative] = stamp
                digests.add(digest)
                if digest == entry.approved_digest:
                    compatible.add(digest)
                else:
                    uncertain = True
            for relative, stamp in stamps.items():
                check()
                with self.open(relative) as (stream, visible):
                    if visible != stamp:
                        return Inventory('incomplete')
                    if (manual and relative == manual.relative and not uncertain
                            and Path(relative).suffix.lower() == '.pdf'
                            and visible[2] <= LIMITS['nativeManual']
                            and os.fstat(stream.fileno()).st_nlink == 1
                            and valid_content('nativeManual', 'application/pdf', stream)):
                        receipt = encode(receipt_record(
                            game_id=game_id, kind='nativeManual', path=str(self.root / relative),
                            sha256=manual.approved_digest, size=stamp[2], stamp=stamp,
                            generation=generation))
            if scope.directory is not None and self.members(scope.directory, check) != expected:
                return Inventory('incomplete', frozenset(digests))
            if receipt is not None:
                with self.open(manual.relative) as (_, visible):
                    if visible != stamps[manual.relative]:
                        return Inventory('incomplete', frozenset(digests))
                if len(receipt) > MAX_RECEIPT_BYTES:
                    receipt = None
        except (OSError, ValueError):
            return Inventory('incomplete', frozenset(digests))
        if self.scopes.get((game_id, kind)) != scope or len(compatible) > 1 or uncertain:
            return Inventory('incomplete', frozenset(digests))
        return Inventory('reused-native' if compatible else 'missing', frozenset(digests), receipt)

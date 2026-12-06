"""Bounded native document inventory and reviewed fixture reconciliation."""
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from xml.etree.ElementTree import ParseError

from collect_native_evidence import MAX_GAMELIST_BYTES, MAX_ROWS, directory, metadata, stable_file
from enrichment import ROM_ROOTS, identity, parse_gamelist
from native_documents import MAX_RECEIPT_BYTES, receipt_record
from shared_media import DIRECTORY_FLAGS, DOCUMENTS, LIMITS, encode, file_stamp, reference, valid_content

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
    witness: dict | None = None


def directory_stamp(path, *, known=None, check=lambda: None):
    fd = directory(path)
    try:
        stamp = file_stamp(os.fstat(fd))
        if known is not None:
            with os.scandir(fd) as entries:
                for entry in entries:
                    check()
                    if entry.name not in known or not entry.is_file(follow_symlinks=False):
                        raise ValueError('Unmapped native document')
            if file_stamp(os.fstat(fd)) != stamp:
                raise OSError('Native document directory changed during inventory')
        return stamp
    finally:
        os.close(fd)


def document_directory(root, folder, known=None, check=lambda: None):
    """An absent directory needs a stable existing parent as its witness."""
    stamps = []
    for index, path in enumerate((root, root / 'media', root / 'media' / folder)):
        try:
            stamps.append(directory_stamp(path, known=known if index == 2 else None, check=check))
        except FileNotFoundError:
            if not stamps:
                raise
            break
    return stamps


class InstalledGamelist:
    """Keep one parsed system snapshot, keyed by current file and directory stamps."""

    def __init__(self):
        self.snapshot = None
        self.document_stamps = {}

    def read(self, root, system, scope, check):
        check()
        stamp = metadata(root / 'gamelist.xml')
        root_stamp = directory_stamp(root)
        key = scope, stamp, root_stamp
        if self.snapshot is not None and self.snapshot[0] == key:
            return self.snapshot
        raw, stamp, root_stamp = stable_file(root, 'gamelist.xml', MAX_GAMELIST_BYTES, check=check)
        rows = {}
        assigned = {kind: set() for kind in DOCUMENTS}
        try:
            for index, row in enumerate(parse_gamelist(system, scope, raw, evidence=True), 1):
                check()
                path = row['path']
                if (index > MAX_ROWS or not identity(system, path) or not path.startswith(scope + '/')
                        or path in rows):
                    raise ValueError('Invalid or ambiguous native gamelist')
                rows[path] = row['manual'], row['tips']
                for kind, (tag, folder, _) in DOCUMENTS.items():
                    prefix = 'media/' + folder + '/'
                    if row[tag] is not None:
                        relative = reference(kind, row[tag].removeprefix(scope + '/'))
                        if relative and relative.startswith(prefix):
                            assigned[kind].add(relative[len(prefix):])
        except (ValueError, ParseError, RecursionError):
            rows = {}
        key = scope, {'status': 'observed', 'stamp': stamp}, root_stamp
        if key != (scope, metadata(root / 'gamelist.xml'), directory_stamp(root)):
            raise ValueError('Native gamelist changed during parsing')
        check()
        self.document_stamps.clear()
        self.snapshot = key, rows, assigned
        return self.snapshot

    def document_scope(self, root, folder, known, check):
        stamps = document_directory(root, folder)
        if self.document_stamps.get(folder) != stamps:
            if document_directory(root, folder, known, check) != stamps:
                raise ValueError('Native document directory changed during inventory')
            self.document_stamps[folder] = stamps
        return stamps


def installed_document_inventory(catalog, game_id, target, kind, check, gamelist=None):
    """Recheck one exact installed target. Never use cache absence as evidence."""
    saved = getattr(catalog, 'saved_native', None)
    generation = saved.get('generation') if isinstance(saved, dict) else None
    if (kind not in DOCUMENTS or not isinstance(generation, str) or not DIGEST.fullmatch(generation)
            or saved.get('cacheOnly') is not True
            or game_id not in catalog.games or catalog.targets.get(game_id) != target
            or not isinstance(target, tuple) or len(target) != 2 or not identity(*target)):
        return Inventory('unknown')
    system, path = target
    scope = next((prefix + system for prefix in ROM_ROOTS if path.startswith(prefix + system + '/')), None)
    if scope is None or len(path) > 4096 or path.count('/') > 32:
        return Inventory('unknown')
    root = Path(scope)
    tag, folder, _ = DOCUMENTS[kind]
    column = 0 if tag == 'manual' else 1
    try:
        check()
        rom_path = root / path[len(scope) + 1:]
        rom = metadata(rom_path)
        if rom['status'] != 'observed':
            return Inventory('incomplete')
        gamelist = gamelist or InstalledGamelist()
        (_, stamp, root_stamp), rows, assigned = gamelist.read(root, system, scope, check)
        if path not in rows:
            return Inventory('incomplete')
        candidate = rows[path][column]
        if candidate is not None:
            relative = reference(kind, candidate.removeprefix(scope + '/'))
            if relative is None:
                return Inventory('incomplete')
            result = 'native-reference'
        else:
            check()
            # A file referenced by another exact gamelist row is accounted for.
            # Any unreferenced item keeps coverage incomplete.
            stamps = gamelist.document_scope(root, folder, assigned[kind], check)
            if stamps[0] != root_stamp:
                return Inventory('incomplete')
            result = 'missing'
        check()
        if (metadata(root / 'gamelist.xml') != stamp
                or metadata(rom_path) != rom
                or directory_stamp(root) != root_stamp
                or (candidate is None and document_directory(root, folder) != stamps)):
            return Inventory('incomplete')
        current = getattr(catalog, 'saved_native', None)
        if (not isinstance(current, dict) or current.get('cacheOnly') is not True
                or current.get('generation') != generation or game_id not in catalog.games
                or catalog.targets.get(game_id) != target):
            return Inventory('incomplete')
        witness = ({'scope': scope, 'folder': folder, 'gamelist': list(stamp['stamp']),
                    'directories': [list(item) for item in stamps]} if candidate is None else None)
        return Inventory(result, witness=witness)
    except (OSError, ValueError, ParseError, RecursionError):
        return Inventory('incomplete')


def document_witness_current(witness):
    root = Path(witness['scope'])
    stamp = metadata(root / 'gamelist.xml')
    return (stamp['status'] == 'observed' and list(stamp['stamp']) == witness['gamelist']
            and [list(item) for item in document_directory(root, witness['folder'])] == witness['directories'])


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

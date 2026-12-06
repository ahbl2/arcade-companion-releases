"""Authorize references from pinned Recalbox metadata and audit local storage offline."""
import hashlib
import json
import os
import stat
from contextlib import ExitStack, contextmanager
from collections import Counter
from pathlib import Path

from manuals import BUDGET, raise_walk_error
from native_library import read_stable
from shared_media import DOCUMENTS, MAX_INDEX, DIGEST, LIMITS, digest, file_stamp, open_media, reference

FIELDS = {'scope', 'path', 'sha256', 'bytes', 'edition', 'source', 'rights', 'readability'}
MIN_FREE_PERCENT = 15
MAX_RECEIPT_BYTES = 32 * 1024


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate document record key')
    return result


def read_approvals(path, pin):
    raw = read_stable(path, MAX_INDEX)
    if not DIGEST.fullmatch(pin) or digest(raw) != pin:
        raise ValueError('Document approval digest mismatch')
    records = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(records, dict):
        raise ValueError('Expected a document approval object')
    for game_id, documents in records.items():
        if (len(game_id) != 32 or not all(c in '0123456789abcdef' for c in game_id)
                or not isinstance(documents, dict) or not documents.keys() <= DOCUMENTS.keys()):
            raise ValueError('Invalid document approval identity or kind')
        for kind, record in documents.items():
            if (not isinstance(record, dict) or record.keys() != FIELDS
                    or any(not isinstance(record[key], str) or not record[key].strip()
                           for key in FIELDS - {'bytes'})
                    or type(record['bytes']) is not int or not 0 < record['bytes'] <= LIMITS[kind]
                    or not DIGEST.fullmatch(record['sha256'])
                    or reference(kind, record['path']) != record['path']):
                raise ValueError('Invalid document approval')
    return records


def content_hash(stream):
    hasher = hashlib.sha256()
    while chunk := stream.read(65_536):
        hasher.update(chunk)
    return hasher.hexdigest()


def enforce_budget(total, planned=0):
    if total + planned > BUDGET:
        raise ValueError('Document storage exceeds 50 GB aggregate budget')


def has_headroom(free, capacity, planned=0):
    return capacity > 0 and (free - planned) * 100 >= capacity * MIN_FREE_PERCENT


def native_generation(catalog):
    native = getattr(catalog, 'native', None)
    generation = native.get('generation') if isinstance(native, dict) else None
    return generation if isinstance(generation, str) and DIGEST.fullmatch(generation) else None


def receipt_record(*, game_id, kind, path, sha256, size, stamp, generation):
    return {'version': 1, 'gameId': game_id, 'kind': kind, 'path': path,
            'sha256': sha256, 'bytes': size, 'fileStamp': list(stamp),
            'catalogGeneration': generation}


def matches_receipt(raw, *, game_id, kind, path, sha256, size, stamp, generation):
    """Match one private fixture receipt against an already authorized, open file."""
    if type(raw) is not bytes or len(raw) > MAX_RECEIPT_BYTES:
        return False
    try:
        record = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return False
    expected = receipt_record(game_id=game_id, kind=kind, path=path, sha256=sha256,
                              size=size, stamp=stamp, generation=generation)
    return (type(record) is dict and record.keys() == expected.keys()
            and all(type(record[key]) is type(value) and record[key] == value
                    for key, value in expected.items())
            and all(type(value) is int for value in record['fileStamp']))


class NativeDocuments:
    def __init__(self, catalog, shared, approvals, store_bytes, *, audit=False):
        self._catalog = catalog
        self._generation = native_generation(catalog)
        self.entries = {}
        self.verified = set()
        self.digests = {}
        self.details = {}
        self.inventory = {}
        self.counts = {kind: Counter() for kind in DOCUMENTS}
        candidates = shared.documents if shared else {}
        issues = shared.issues if shared else {}
        files = {}
        checked = {}
        for game_id in sorted(catalog.games):
            row = self.inventory[game_id] = {}
            for kind in DOCUMENTS:
                key = game_id, kind
                candidate = candidates.get(key)
                approval = approvals.get(game_id, {}).get(kind)
                status = 'no-reference'
                evidence = {}
                if kind + 'Conflict' in issues.get(game_id, ()) or (
                        'titleConflict' in issues.get(game_id, ())):
                    status = 'conflicting-metadata'
                elif kind + 'Invalid' in issues.get(game_id, ()):
                    status = 'unsupported-or-invalid-reference'
                elif candidate:
                    scope, relative, sources = candidate
                    evidence = {'scope': scope, 'path': relative, 'gamelistSha256': sources}
                    if not approval or (approval['scope'], approval['path']) != (scope, relative):
                        status = 'needs-approval'
                    elif scope not in shared.roots:
                        status = 'root-unmapped'
                    else:
                        root = shared.roots[scope]
                        status, stamp = self.check_file(root, relative, kind, approval, checked, audit)
                        if status == 'available':
                            files[root, relative] = approval['bytes']
                            self.entries[key] = root, relative, stamp, approval['sha256']
                            self.digests[root, relative] = approval['sha256']
                            self.details.setdefault(game_id, {})[kind] = f'/shared/{game_id}/{kind}'
                self.counts[kind][status] += 1
                row[kind] = {'status': status, **evidence}
                if approval:
                    row[kind]['approval'] = approval
        self.indexed_bytes = sum(files.values())
        self.unique_files = len(files)
        enforce_budget(store_bytes + self.indexed_bytes)

    def open(self, entry, kind):
        return self._open(entry, kind)

    @contextmanager
    def open_with_receipt(self, game_id, kind, receipt):
        """Offline adapter for a trusted fixture caller with one optional JSON receipt."""
        entry = self.entries.get((game_id, kind))
        if entry is None or game_id not in self._catalog.games:
            raise OSError('Document unavailable')
        with ExitStack() as stack:
            try:
                opened = stack.enter_context(self._open(entry, kind, game_id, receipt))
            except OSError:
                raise OSError('Document unavailable') from None
            yield opened

    @contextmanager
    def _open(self, entry, kind, game_id=None, receipt=None):
        root, relative, stamp, sha256 = entry
        key = stamp, sha256
        with open_media(root, relative, kind, expected_stamp=stamp) as (stream, size, mime):
            if key not in self.verified:
                generation = self._generation
                receipt_matches = (
                    receipt is not None and kind == 'nativeManual' and generation is not None
                    and generation == native_generation(self._catalog)
                    and matches_receipt(receipt, game_id=game_id, kind=kind,
                                        path=str(root / relative), sha256=sha256, size=size,
                                        stamp=stamp, generation=generation))
                if ((not receipt_matches and content_hash(stream) != sha256)
                        or file_stamp(os.fstat(stream.fileno())) != stamp):
                    raise OSError('Document content differs from its approval')
                if not receipt_matches:
                    self.verified.add(key)
                stream.seek(0)
            yield stream, size, mime

    @staticmethod
    def check_file(root, relative, kind, approval, checked, audit):
        key = root, relative, kind
        if key not in checked:
            try:
                with open_media(root, relative, kind, validate=audit) as (stream, size, _):
                    stamp = file_stamp(os.fstat(stream.fileno()))
                    sha256 = content_hash(stream) if audit else None
                    if file_stamp(os.fstat(stream.fileno())) != stamp:
                        raise OSError('Document changed during review')
                    checked[key] = ('available', stamp, size, sha256)
            except FileNotFoundError:
                checked[key] = ('missing-file', None, None, None)
            except OSError:
                checked[key] = ('rejected-file', None, None, None)
        status, stamp, size, sha256 = checked[key]
        if status == 'available' and (size != approval['bytes'] or (audit and sha256 != approval['sha256'])):
            return 'approval-mismatch', None
        return status, stamp

    def audit_storage(self, shared, store_bytes, capacity_roots):
        """Count actual document trees including unindexed material and staging."""
        total = store_bytes
        walked = set()
        for root in (shared.roots.values() if shared else ()):
            for _, directory, _ in DOCUMENTS.values():
                folder = root / 'media' / directory
                if folder in walked:
                    continue
                walked.add(folder)
                for path in (*reversed(folder.parents), folder):
                    try:
                        mode = path.lstat().st_mode
                    except FileNotFoundError:
                        break
                    if not stat.S_ISDIR(mode):
                        raise ValueError('Document inventory requires real directories')
                else:
                    for current, dirs, files in os.walk(folder, onerror=raise_walk_error):
                        for name in dirs + files:
                            info = (Path(current) / name).lstat()
                            if stat.S_ISDIR(info.st_mode):
                                continue
                            if not stat.S_ISREG(info.st_mode):
                                raise ValueError('Document inventory requires regular files')
                            total += info.st_size
                            enforce_budget(total)
        disks = []
        seen = set()
        for root in capacity_roots:
            info = root.stat()
            if info.st_dev in seen:
                continue
            seen.add(info.st_dev)
            disk = os.statvfs(root)
            free = disk.f_bavail * disk.f_frsize
            capacity = disk.f_blocks * disk.f_frsize
            disks.append({'freeBytes': free, 'totalBytes': capacity,
                          'headroomMet': has_headroom(free, capacity)})
        return total, disks

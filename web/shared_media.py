"""Build and load a pinned Recalbox snapshot. Open only indexed media, read-only."""
import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path
from types import MappingProxyType

from enrichment import MAX_XML, clean, identity, parse_gamelist, parts, release, title_key

DOCUMENTS = {'nativeManual': ('manual', 'manuals', '.pdf'),
             'nativeTips': ('tips', 'tipsandtricks', '.txt')}
DIRECTORIES = {'artwork': 'images', 'screenshot': 'screenshots', 'video': 'videos',
               **{kind: spec[1] for kind, spec in DOCUMENTS.items()}}
ARTWORK_GROUPS = (
    ('cover', ('boxes', 'boxart', 'covers', 'posters', 'flyers')),
    ('logo', ('titles', 'marquees', 'marquee', 'wheels')),
    ('box3d', ('box3d',)),
    ('composite', ('images',)),
    ('screenshot', ('screenshots',)),
)
ROOT_ARTWORK = {('scummvm', 'boxart'): 'cover', ('daphne', 'mixart'): 'composite'}


def root_artwork_group(system, relative):
    segments = relative.split('/')
    if len(segments) == 2:
        return ROOT_ARTWORK.get((system, segments[0]))


def artwork_group(system, relative):
    segments = relative.split('/')
    if segments[0] == 'media':
        return next((group for group, folders in ARTWORK_GROUPS if segments[1] in folders), None)
    return root_artwork_group(system, relative)


ARTWORK_DIRS = frozenset(folder for _, folders in ARTWORK_GROUPS for folder in folders)
FORMATS = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
           '.pdf': 'application/pdf', '.txt': 'text/plain; charset=utf-8',
           '.webp': 'image/webp', '.mp4': 'video/mp4', '.webm': 'video/webm'}
LIMITS = {'video': 256 * 1024 * 1024, 'artwork': 16 * 1024 * 1024,
          'screenshot': 16 * 1024 * 1024, 'nativeManual': 64 * 1024 * 1024,
          'nativeTips': 256 * 1024}
FIELDS = {'description': 'desc', 'releaseDate': 'releasedate',
          'publisher': 'publisher', 'developer': 'developer'}
MAX_INDEX = 32 * 1024 * 1024
DIGEST = re.compile(r'[0-9a-f]{64}')
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def catalog_digest(catalog):
    identities = {game_id: (*target, catalog.games[game_id]['title'])
                  for game_id, target in catalog.targets.items()}
    return digest(encode(identities))


def reference_issue(kind, value, *, system=None):
    if not isinstance(value, str) or len(value) > 4096 or not parts(value):
        return 'invalid-reference-path'
    # Raster paths are opened literally with directory descriptors. The URL only
    # contains the opaque game ID, so a percent sign has no URL semantics here.
    if '%' in value and (kind not in ('artwork', 'screenshot')
                         or re.search(r'%[0-9a-f]{2}', value, re.I)):
        return 'invalid-reference-path'
    segments = value.removeprefix('./').split('/')
    allowed = ARTWORK_DIRS if kind == 'artwork' else (DIRECTORIES[kind],)
    standard = 3 <= len(segments) <= 32 and segments[0] == 'media' and segments[1] in allowed
    if not standard and not (kind == 'artwork' and root_artwork_group(system, '/'.join(segments))):
        return 'reference-outside-media-directory'
    suffix = Path(segments[-1]).suffix.lower()
    mime = FORMATS.get(suffix)
    valid_format = (suffix == DOCUMENTS[kind][2] if kind in DOCUMENTS
                    else mime and mime.startswith('video/' if kind == 'video' else 'image/'))
    if not valid_format:
        return 'unsupported-extension'
    return None


def reference(kind, value, *, system=None):
    if reference_issue(kind, value, system=system) is None:
        return value.removeprefix('./')


def shared_route(url, shared):
    if shared and not (url.scheme or url.netloc or url.query or url.fragment):
        match = re.fullmatch(r'/shared/([0-9a-f]{32})/(artwork|screenshot|video)', url.path)
        if match and (entry := shared.entries.get(match.groups())):
            return match[2], entry
        alternate = re.fullmatch(r'/shared/([0-9a-f]{32})/artwork/([1-9][0-9]?)', url.path)
        if alternate and (entry := shared.artwork_fallbacks.get(alternate.groups())):
            return 'artwork', entry
    return None


def stage(catalog, exports):
    """Join exact system/path first, then cross-check the title as evidence."""
    return stage_parsed(catalog, (
        (system, scope, digest(raw), parse_gamelist(system, scope, raw))
        for system, scope, raw in exports
    ))


def stage_parsed(catalog, exports, *, exact_path=False):
    ids = {target: game_id for game_id, target in catalog.targets.items()}
    if len(ids) != len(catalog.targets):
        raise ValueError('Duplicate catalog identity')
    candidates = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    issues = defaultdict(set)
    counts = Counter()
    media_tags = (('artwork', 'image'), ('screenshot', 'screenshot'), ('video', 'video'),
                  *((kind, spec[0]) for kind, spec in DOCUMENTS.items()))
    for system, cabinet_dir, source, rows in exports:
        if not identity(system, cabinet_dir) or cabinet_dir.rsplit('/', 1)[-1] != system:
            raise ValueError('Invalid system export scope')
        for row in rows:
            target = identity(system, row['path'])
            game_id = ids.get(target)
            if game_id is None:
                counts['outsideCatalog' if target else 'invalidIdentity'] += 1
                continue
            counts['matchedRows'] += 1
            title = clean(row['name'])
            if not exact_path and (not title or title_key(title) != title_key(catalog.games[game_id]['title'])):
                issues[game_id].add('titleConflict')
                continue
            for field, tag in FIELDS.items():
                value = release(row[tag]) if field == 'releaseDate' else clean(row[tag])
                if value:
                    candidates[game_id][field][value].add(source)
                elif row[tag]:
                    issues[game_id].add(field + 'Invalid')
            for kind, tag in media_tags:
                raw_ref = row[tag]
                if not raw_ref:
                    continue
                if raw_ref.startswith(cabinet_dir + '/'):
                    raw_ref = raw_ref[len(cabinet_dir) + 1:]
                value = reference(kind, raw_ref, system=system)
                if value:
                    # Preserve the cabinet system directory as part of the private scope.
                    candidates[game_id][kind][(cabinet_dir, value)].add(source)
                else:
                    issues[game_id].add(kind + 'Invalid')
    records = {}
    for game_id, fields in candidates.items():
        record = {}
        if 'titleConflict' in issues[game_id]:
            continue
        for field, values in fields.items():
            if field in DOCUMENTS and field + 'Invalid' in issues[game_id]:
                continue
            if len(values) != 1:
                issues[game_id].add(field + 'Conflict')
                continue
            value, sources = next(iter(values.items()))
            record[field] = [value, sorted(sources)]
            counts[field] += 1
        if record:
            records[game_id] = record
    return {'version': 1, 'catalog': catalog_digest(catalog), 'records': records,
            'issues': {key: sorted(value) for key, value in issues.items() if value},
            'counts': dict(counts)}


def signature(mime, header):
    if mime == 'application/pdf':
        return bool(re.match(rb'%PDF-[12]\.[0-9](?:[\r\n]|$)', header))
    if mime == 'image/webp':
        return header.startswith(b'RIFF') and header[8:12] == b'WEBP'
    if mime == 'video/mp4':
        return len(header) >= 12 and header[4:8] == b'ftyp' and int.from_bytes(header[:4], 'big') >= 16
    return header.startswith({'image/png': b'\x89PNG\r\n\x1a\n', 'image/jpeg': b'\xff\xd8\xff',
                              'video/webm': b'\x1a\x45\xdf\xa3'}[mime])


def file_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def valid_content(kind, mime, stream):
    if kind == 'nativeManual':
        if not signature(mime, stream.read(12)):
            return False
        size = os.fstat(stream.fileno()).st_size
        stream.seek(max(0, size - 1024))
        return stream.read(1024).rstrip().endswith(b'%%EOF')
    if kind != 'nativeTips':
        return signature(mime, stream.read(12))
    try:
        raw = stream.read(LIMITS[kind] + 1)
        value = raw.decode('utf-8-sig')
    except UnicodeError:
        return False
    return (len(raw) <= LIMITS[kind] and bool(value.strip())
            and not re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]', value))


class MediaRejected(OSError):
    def __init__(self, reason, size=None, mime=None):
        super().__init__(reason)
        self.reason, self.size, self.mime = reason, size, mime


@contextmanager
def open_media(root, relative, kind, *, expected_stamp=None, validate=True):
    """Walk from / with directory descriptors and reject links at every component."""
    if reference(kind, relative, system=root.name) != relative:
        raise MediaRejected('invalid-reference-path')
    fd = os.open('/', DIRECTORY_FLAGS)
    try:
        segments = (*root.parts[1:], *relative.split('/'))
        for segment in segments[:-1]:
            child = os.open(segment, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        leaf = os.open(segments[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(leaf, 'rb') as stream:
            info = os.fstat(stream.fileno())
            mime = FORMATS[Path(relative).suffix.lower()]
            reason = None
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                reason = 'nonregular-or-hardlinked-file'
            elif not 0 < info.st_size <= LIMITS[kind]:
                reason = 'empty-file' if info.st_size == 0 else 'file-too-large'
            elif expected_stamp is not None and file_stamp(info) != expected_stamp:
                reason = 'changed-file'
            elif validate and not valid_content(kind, mime, stream):
                reason = 'signature-mismatch'
            if reason:
                raise MediaRejected(reason, info.st_size, mime)
            stream.seek(0)
            yield stream, info.st_size, mime
    finally:
        os.close(fd)


class SharedMedia:
    def __init__(self, catalog, index, expected, roots=()):
        with index.open('rb') as stream:
            raw = stream.read(MAX_INDEX + 1)
        if len(raw) > MAX_INDEX or not DIGEST.fullmatch(expected) or digest(raw) != expected:
            raise ValueError('Shared index size or digest mismatch')
        self._load(catalog, json.loads(raw), roots)

    @classmethod
    def from_exports(cls, catalog, exports, roots):
        instance = cls.__new__(cls)
        instance._load(catalog, stage(catalog, exports), roots)
        return instance

    @classmethod
    def from_parsed_exports(cls, catalog, exports, roots):
        instance = cls.__new__(cls)
        instance._load(catalog, stage_parsed(catalog, exports), roots)
        return instance

    @classmethod
    def from_index_data(cls, catalog, data, roots, *, credit, artwork_fallbacks=None):
        instance = cls.__new__(cls)
        instance._load(catalog, data, roots, credit=credit)
        alternates = {}
        for game_id, entries in (artwork_fallbacks or {}).items():
            urls = []
            kinds = []
            system = catalog.targets[game_id][0]
            for number, entry in enumerate(entries, 1):
                alternates[game_id, str(number)] = entry
                urls.append(f'/shared/{game_id}/artwork/{number}')
                kinds.append(artwork_group(system, entry[1]))
            catalog.games[game_id].update(artFallbacks=urls, artFallbackKinds=kinds)
        instance.artwork_fallbacks = MappingProxyType(alternates)
        return instance

    def _load(self, catalog, data, roots, *, credit='Recalbox gamelist export'):
        # Callers supply either a pinned disk index or a freshly staged export.
        if data['version'] != 1 or data['catalog'] != catalog_digest(catalog):
            raise ValueError('Shared index catalog or version mismatch')
        mapped = {}
        for scope, root in roots:
            if (scope in mapped or not identity(scope.rsplit('/', 1)[-1], scope)
                    or not root.is_absolute() or '..' in root.parts or root.anchor != '/'
                    or root == Path('/')):
                raise ValueError('Invalid or duplicate shared root')
            mapped[scope] = root

        entries, updates, details, documents = {}, {}, {}, {}
        self.roots = MappingProxyType(mapped)
        self.artwork_fallbacks = MappingProxyType({})
        self.issues = data['issues']
        for game_id, record in data['records'].items():
            system, path = catalog.targets[game_id]
            summary, detail, provenance = {}, {}, {}
            for field, (value, sources) in record.items():
                if not sources or not all(DIGEST.fullmatch(source) for source in sources):
                    raise ValueError('Invalid gamelist provenance')
                if field in DIRECTORIES:
                    scope, relative = value
                    if (not identity(system, scope) or scope.rsplit('/', 1)[-1] != system
                            or not path.startswith(scope + '/') or reference(field, relative, system=system) != relative):
                        raise ValueError('Invalid indexed media scope or reference')
                    if field in DOCUMENTS:
                        documents[game_id, field] = (scope, relative, sources)
                        continue
                    if scope not in mapped:
                        continue
                    entries[game_id, field] = (mapped[scope], relative)
                    url = f'/shared/{game_id}/{field}'
                    if field == 'artwork':
                        summary.update(art=url, artCredit=credit, artKind=artwork_group(system, relative))
                    else:
                        detail[field] = url
                elif field == 'releaseDate' and value and release(value) == value:
                    summary['year'] = int(value[:4])
                    detail['releaseDate'] = value
                elif field in ('description', 'publisher', 'developer') and value and clean(value) == value:
                    summary[field] = value
                    if field == 'description':
                        summary['descriptionSource'] = credit
                else:
                    raise ValueError('Invalid indexed metadata')
                provenance[field] = sources
            detail['sharedSources'] = provenance
            updates[game_id] = summary
            details[game_id] = detail
        self.documents = MappingProxyType(documents)
        self.entries = MappingProxyType(entries)
        self.details = details
        for game_id, update in updates.items():
            catalog.games[game_id].update(update)


def main():
    from app import local_key
    from catalog import Catalog, ROOT, SIBLING

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--database', type=Path, default=SIBLING / 'controls.sqlite')
    parser.add_argument('--gamelist', action='append', nargs=3, required=True,
                        metavar=('SYSTEM', 'CABINET_DIR', 'XML'))
    args = parser.parse_args()
    output = args.output.resolve()
    if ROOT not in output.parents or output.exists():
        parser.error('Output must be a new file inside this workspace')

    def exports():
        for system, scope, filename in args.gamelist:
            with Path(filename).open('rb') as stream:
                yield system, scope, stream.read(MAX_XML + 1)

    snapshot = stage(Catalog(args.database, local_key()), exports())
    raw = encode(snapshot)
    if len(raw) > MAX_INDEX:
        parser.error('Shared index exceeds size limit')
    with tempfile.NamedTemporaryFile(dir=output.parent) as file:
        file.write(raw)
        file.flush()
        os.fsync(file.fileno())
        os.chmod(file.name, 0o400)
        os.link(file.name, output)
    print(json.dumps({'sha256': digest(raw), 'counts': snapshot['counts'],
                      'gamesWithIssues': len(snapshot['issues'])}))


if __name__ == '__main__':
    main()

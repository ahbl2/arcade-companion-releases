"""Offline exact-identity enrichment and discovery reports. No HTTP or cabinet I/O."""
import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path

from catalog import Catalog, ROOT, SIBLING, text

AUDIT = ROOT.parent / 'recalbox-audit' / 'ultimate-arcade' / 'evidence'
ROM_ROOTS = ('/recalbox/share/roms/', '/recalbox/share_init/roms/')
FIELDS = ('description', 'releaseDate', 'artwork', 'screenshot')
RASTER = {'.png': ('png_pipe', b'\x89PNG\r\n\x1a\n'),
          '.jpg': ('jpeg_pipe', b'\xff\xd8\xff'), '.jpeg': ('jpeg_pipe', b'\xff\xd8\xff')}
MAX_XML = 32 * 1024 * 1024
MAX_INPUT = 8 * 1024 * 1024
MAX_THUMB = 256 * 1024
MAX_THUMBNAILS = 500
MAX_THUMB_BYTES = 32 * 1024 * 1024


def parts(value, absolute=False):
    if not isinstance(value, str) or value.startswith('/') != absolute:
        return None
    if any(ord(c) < 32 or ord(c) == 127 or c in '\\:' for c in value):
        return None
    if value.startswith('./'):
        value = value[2:]
    segments = value.lstrip('/').split('/') if absolute else value.split('/')
    if not all(piece and piece not in ('.', '..') for piece in segments):
        return None
    return segments


def identity(system, path):
    if (isinstance(system, str) and re.fullmatch(r'[a-z0-9_-]+', system)
            and parts(path, absolute=True) and path.startswith(ROM_ROOTS)
            and not path.startswith('//')):
        return system, path
    return None


def local_raster(root, name):
    segments = parts(name) if isinstance(name, str) and '%' not in name else None
    if root is None or not segments:
        return None
    path = root
    for segment in segments:
        path = path / segment
        if path.is_symlink():
            return None
    if path.suffix.lower() in RASTER and path.is_file() and path.stat().st_size <= MAX_INPUT:
        return path
    return None


def clean(value):
    if not isinstance(value, str) or len(value) > 12000:
        return ''
    # Free-text filesystem references have no place in a public projection.
    if re.search(r'file:|(?:^|[\s(\[\x22\x27])(?:/|~[/\\]|\.\.?[/\\])\S|[a-z]:[/\\]|\\\\',
                 value, re.I):
        return ''
    return text(value)


def release(value):
    if not isinstance(value, str):
        return None
    if re.fullmatch(r'(?:19|20)\d{2}|2100', value):
        return value
    if re.fullmatch(r'\d{8}(?:T000000)?', value):
        value = f'{value[:4]}-{value[4:6]}-{value[6:8]}'
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value) and release(value[:4]):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return None


def parse_gamelist(system, cabinet_dir, raw, *, evidence=False):
    if not identity(system, cabinet_dir) or len(raw) > MAX_XML:
        raise ValueError('Invalid gamelist scope or size')
    # Accept UTF-8 ES exports without DTDs or custom entities.
    raw = raw.decode('utf-8-sig')
    if re.search(r'<!\s*(DOCTYPE|ENTITY)', raw, re.I):
        raise ValueError('DTD and entities are forbidden')
    root = ET.fromstring(raw)
    if root.tag != 'gameList':
        raise ValueError('Expected a Recalbox gameList')
    for game in root.findall('game'):
        path = game.findtext('path') or ''
        if parts(path):
            path = cabinet_dir + '/' + path.removeprefix('./')
        elif not path.startswith(cabinet_dir + '/'):
            path = ''
        row = {field: game.findtext(tag) for field, tag in (
            ('name', 'name'), ('desc', 'desc'), ('releasedate', 'releasedate'),
            ('image', 'image'), ('screenshot', 'screenshot'), ('video', 'video'),
            ('publisher', 'publisher'), ('developer', 'developer'), ('genre', 'genre'),
            ('genreid', 'genreid'), ('players', 'players'), ('rating', 'rating'))}
        reference_tags = ('manual', 'tips')
        if evidence:
            paths = game.findall('path')
            if len(paths) != 1 or len(paths[0]):
                path = ''
            reference_tags += ('image', 'screenshot', 'video', 'maps', 'favorite', 'lastplayed', 'playcount')
        for tag in reference_tags:
            nodes = game.findall(tag)
            row[tag] = ((nodes[0].text or '') if len(nodes) == 1 and not len(nodes[0])
                        else '\x00' if nodes else None)
        yield dict(row, system=system, path=path)


def title_key(value):
    return ' '.join(value.split()).casefold()


class Import:
    def __init__(self, catalog):
        self.catalog = catalog
        self.ids = {target: key for key, target in catalog.targets.items()}
        self.candidates = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
        self.media_refs = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
        self.issues = defaultdict(lambda: defaultdict(set))
        self.stats = defaultdict(Counter)

    def add(self, rows, source, media_scope=None):
        for row in rows:
            key = identity(row.get('system'), row.get('path'))
            if key is None:
                self.stats[source]['invalidIdentity'] += 1
                continue
            game_id = self.ids.get(key)
            if game_id is None:
                self.stats[source]['outsideActiveCatalog'] += 1
                continue
            self.stats[source]['matchedRows'] += 1
            title = clean(row.get('name'))
            self.stats[source]['artworkReferences'] += bool(row.get('image'))
            self.stats[source]['screenshotReferences'] += bool(row.get('screenshot'))
            if not title or title_key(title) != title_key(self.catalog.games[game_id]['title']):
                self.issues[game_id]['titleConflict' if title else 'missingOrUnsafeTitle'].add(source)
                continue
            for field, raw, value in (
                ('description', row.get('desc'), clean(row.get('desc'))),
                ('releaseDate', row.get('releasedate'), release(row.get('releasedate'))),
            ):
                if value:
                    self.candidates[game_id][field][value].add(source)
                elif raw:
                    self.issues[game_id][field + 'Invalid'].add(source)
            for field, tag in (('artwork', 'image'), ('screenshot', 'screenshot')):
                ref = row.get(tag)
                if not ref:
                    continue
                # Rebase only within the explicitly exported cabinet scope.
                if isinstance(ref, str) and media_scope and ref.startswith(media_scope[0] + '/'):
                    ref = ref[len(media_scope[0]) + 1:]
                if not parts(ref) or '%' in ref:
                    self.issues[game_id][field + 'UnsafeReference'].add(source)
                    continue
                reference = ref.removeprefix('./')
                if media_scope:
                    self.media_refs[game_id][field][(media_scope[0], reference)].add(source)
                path = None
                if media_scope and media_scope[1]:
                    root, prefix = media_scope[1]
                    path = local_raster(root, prefix + '/' + reference)
                if path:
                    self.candidates[game_id][field][path].add(source)
                else:
                    self.issues[game_id][field + 'BytesUnavailable'].add(source)

    def resolve(self, game_id, field):
        values = self.candidates[game_id][field]
        references = self.media_refs[game_id][field]
        if len(values) > 1 or len(references) > 1:
            self.issues[game_id][field + 'Conflict'].update(
                source for candidates in (values, references)
                for sources in candidates.values() for source in sources)
        elif values:
            value, sources = next(iter(values.items()))
            return value, sorted(sources)
        return None, []


def thumbnail(path):
    """Use the installed offline decoder on one bounded raster, stripping metadata."""
    demuxer, signature = RASTER[path.suffix.lower()]
    with path.open('rb') as file:
        data = file.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT or not data.startswith(signature):
        return None
    result = subprocess.run(
        ['ffmpeg', '-nostdin', '-v', 'error', '-max_alloc', '67108864',
         '-protocol_whitelist', 'pipe', '-max_pixels', '16000000', '-threads', '1',
         '-f', demuxer, '-i', 'pipe:0', '-map_metadata', '-1', '-filter_threads', '1',
         '-vf', "scale=w='min(320,iw)':h='min(320,ih)':force_original_aspect_ratio=decrease",
         '-frames:v', '1', '-threads', '1', '-c:v', 'png', '-f', 'image2pipe', 'pipe:1'],
        input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False)
    if result.returncode == 0 and len(result.stdout) <= MAX_THUMB and result.stdout.startswith(RASTER['.png'][1]):
        return result.stdout
    return None


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def build(importer, destination, prepare=0):
    catalog = importer.catalog
    records, gaps, manuals, credits = {}, {}, {}, {}
    coverage = defaultdict(Counter)
    attempts = stored_bytes = 0
    if prepare:
        (destination / 'artwork').mkdir()
        (destination / 'screenshots').mkdir()
    for game_id, game in sorted(catalog.games.items()):
        counts = coverage[game['system']]
        counts['active'] += 1
        counts['existingDescriptions'] += bool(game['description'])
        counts['existingReleaseYears'] += bool(game['year'])
        counts['existingCabinetPreviews'] += bool(game['art'])
        fields = {}
        missing = []
        for field in FIELDS:
            value, sources = importer.resolve(game_id, field)
            if value is None:
                missing.append(field)
                continue
            if field in ('artwork', 'screenshot'):
                counts[field + 'LocalCandidates'] += 1
                if attempts >= prepare or stored_bytes >= MAX_THUMB_BYTES:
                    missing.append(field)
                    importer.issues[game_id][field + 'ThumbnailNotPrepared'].update(sources)
                    continue
                attempts += 1
                try:
                    raster = thumbnail(value)
                except subprocess.TimeoutExpired:
                    raster = None
                if raster is None or stored_bytes + len(raster) > MAX_THUMB_BYTES:
                    missing.append(field)
                    importer.issues[game_id][field + 'ThumbnailRejected'].update(sources)
                    continue
                folder = 'artwork' if field == 'artwork' else 'screenshots'
                filename = game_id + '.png'
                (destination / folder / filename).write_bytes(raster)
                stored_bytes += len(raster)
                value = f'{folder}/{filename}'
                if field == 'artwork':
                    credits[game_id] = {'credit': 'Operator-approved local export. ' + ', '.join(sources)}
            counts[field] += 1
            fields[field] = {'value': value, 'sources': sources}
        if fields:
            records[game_id] = fields
        issues = importer.issues[game_id]
        if any(name.endswith('Conflict') for name in issues):
            counts['gamesWithConflicts'] += 1
        if missing or issues:
            gaps[game_id] = {'missing': missing, 'issues': {k: sorted(v) for k, v in issues.items()}}
        manual = catalog.manuals.get(game_id)
        counts['manualLeadTitles'] += bool(manual)
        rom_label = Path(catalog.targets[game_id][1]).name
        revision = re.findall(r'\((Rev(?:ision)?[ .-]+[a-z0-9.]+|v\d+(?:\.\d+)*)\)', rom_label, re.I)
        manuals[game_id] = {
            'title': clean(game['title']) or None, 'system': game['system'], 'revision': None,
            'revisionHints': [{'label': label, 'source': 'ROM filename tag', 'verified': False} for label in revision],
            'status': 'edition_and_rights_unverified' if manual else 'discovery_pending',
            'archivedLead': {'label': manual[0], 'url': manual[1]} if manual else None,
        }
    for counts in coverage.values():
        for field in FIELDS:
            counts.setdefault(field, 0)
            counts[field + 'Missing'] = counts['active'] - counts[field]
    totals = Counter()
    for counts in coverage.values():
        totals.update(counts)
    summary = {'totals': totals, 'bySystem': coverage, 'sourceRows': importer.stats,
               'thumbnailAttempts': attempts, 'thumbnailBytes': stored_bytes}
    write_json(destination / 'coverage.json', summary)
    write_json(destination / 'metadata.json', records)
    write_json(destination / 'gaps.json', gaps)
    write_json(destination / 'manual-discovery.json', {
        'policy': {'budgetBytes': 50_000_000_000, 'minimumFreePercent': 15,
                   'requirements': ['Match exact title, system, edition, region and revision using private catalog evidence.',
                                    'Prefer publisher or rights-holder sources and document source and authorization.',
                                    'Store only explicitly authorized readable copies, digest-deduplicated including staging in the budget.',
                                    'Use verified authorized external links when hosting rights or storage are unavailable.',
                                    'Record source, rights, edition, readability and missing reason. Perform acquisition on the development VM.']},
        'games': manuals,
    })
    if prepare:
        write_json(destination / 'artwork' / 'credits.json', credits)
    return summary


def mame_rows(importer, database):
    # The archived MAME table names machine sets, not console ROMs or FBNeo aliases.
    uri = database.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        for system, path in sorted(importer.ids):
            if system != 'mame' or not re.fullmatch(r'/recalbox/share/roms/mame/[a-z0-9_]+\.zip', path):
                continue
            name = Path(path).stem
            row = conn.execute('SELECT raw FROM mame WHERE name = ?', (name,)).fetchone()
            if row:
                data = json.loads(row[0])
                if data.get('FileName') == name:
                    yield {'system': system, 'path': path, 'name': data.get('Name'),
                           'releasedate': data.get('Year')}


def archived_sources(importer):
    for name in ('approved-v43-post-api-inventory.json', 'optimization-live-inventory.json', 'physical-inventory.json'):
        importer.add(json.loads((AUDIT / name).read_text()), name)
    audit = json.loads((AUDIT / 'post-cleanup-gamelist-audit.json').read_text())
    importer.stats['post-cleanup-gamelist-audit.json'].update({
        'scannedGamelists': len(audit['gamelists']), 'parseErrors': len(audit['errors']),
        'reportedUniqueMediaReferences': audit['referenced_media'],
        'staleEntriesExcluded': len(audit['stale_entries']),
    })
    review = json.loads((AUDIT / 'post-cleanup-media-safe-review.json').read_text())
    importer.stats['post-cleanup-media-safe-review.json']['cleanupCandidatesExcluded'] = len(review)
    for table, field in (('identity', 'status'), ('identity_evidence', 'status')):
        uri = (AUDIT / 'curation.sqlite').resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            for system, path, status in conn.execute(
                f'SELECT inventory.system, {table}.path, {table}.{field} FROM {table} JOIN inventory USING(path)'
            ):
                if (system, path) in importer.ids:
                    importer.stats['curation.sqlite/' + table]['matchedReviewRows'] += 1
                    if status == 'conflict':
                        importer.issues[importer.ids[system, path]]['archivedIdentityConflict'].add('curation.sqlite/' + table)
    importer.add(mame_rows(importer, AUDIT / 'metadata.sqlite'), 'metadata.sqlite/MAME machine year')
    clip = {}
    for line in (SIBLING / 'evidence/live-event-state.txt').read_text(errors='replace').splitlines()[:26]:
        key, sep, value = line.partition('=')
        if sep:
            clip[key] = value
    importer.add([{'system': clip.get('SystemId'), 'path': clip.get('GamePath'), 'name': clip.get('Game'),
                   'image': clip.get('ImagePath')}], 'Archived EmulationStation clip')


def main():
    from app import local_key

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='New directory inside this workspace')
    parser.add_argument('--siblings', action='store_true', help='Audit the existing sibling snapshots')
    parser.add_argument('--database', type=Path, default=SIBLING / 'controls.sqlite')
    parser.add_argument('--gamelist', action='append', nargs=3, default=[], metavar=('SYSTEM', 'CABINET_DIR', 'XML'))
    parser.add_argument('--approved-media-root', type=Path,
                        help='Local export with confirmed permission to prepare and serve derivatives for the XML inputs')
    parser.add_argument('--thumbnails', type=int, default=0)
    args = parser.parse_args()
    output = args.output.resolve()
    if ROOT not in output.parents or output.exists():
        parser.error('Output must be a new directory inside this workspace')
    if not 0 <= args.thumbnails <= MAX_THUMBNAILS:
        parser.error(f'Thumbnails must be between 0 and {MAX_THUMBNAILS}')
    if args.thumbnails and not (args.approved_media_root and shutil.which('ffmpeg')):
        parser.error('Thumbnail preparation requires an approved local media root and installed ffmpeg')
    archive = SIBLING / 'evidence' if args.database.resolve() == SIBLING / 'controls.sqlite' else None
    importer = Import(Catalog(args.database, local_key(), archive=archive))
    if args.siblings:
        archived_sources(importer)
    for system, cabinet_dir, file in args.gamelist:
        file = Path(file)
        with file.open('rb') as stream:
            raw = stream.read(MAX_XML + 1)
        source = 'Gamelist export SHA-256 ' + hashlib.sha256(raw).hexdigest()
        importer.add(parse_gamelist(system, cabinet_dir, raw), source,
                     (cabinet_dir, (args.approved_media_root, cabinet_dir.removeprefix('/recalbox/'))
                      if args.approved_media_root and identity(system, cabinet_dir) else None))
    output.mkdir(mode=0o700)
    build(importer, output, args.thumbnails)


if __name__ == '__main__':
    main()

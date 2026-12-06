"""Operator-run diagnostic for artwork in the installed Recalbox catalog."""
import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from catalog import Catalog
from collect_native_evidence import metadata, stable_file
from enrichment import ROM_ROOTS
from installed_gamelists import CREDIT, MAX_SCOPES, collect, scoped_targets, select_artwork
from persistent_state import MARKER
from shared_media import (LIMITS, SharedMedia, catalog_digest, digest, reference_issue, shared_route)

MAX_EXAMPLES = 4
MAX_SELECTED = 24
MAX_DATABASE = 128 * 1024 * 1024
INCOMPLETE = {'media-inventory-limit', 'media-directory-changed', 'media-directory-unreadable',
              'file-probe-time-limit', 'ambiguous-media-stem'}
UNRESOLVED = INCOMPLETE | {'permission-denied', 'file-open-error'}


def report(catalog, selectors=(), *, partition=None, rom_selectors=()):
    requested = scoped_targets(catalog)
    scopes = dict(list(requested.items())[:MAX_SCOPES])
    probe_ids = None
    partition_info = None
    if partition is not None:
        scope, offset, limit = partition
        if scope not in requested or offset < 0 or not 1 <= limit <= 500:
            raise ValueError('Partition requires an exact catalog scope, offset >= 0 and limit 1–500')
        scopes = {scope: requested[scope]}
        games = sorted(game_id for game_id, (system, path) in catalog.targets.items()
                       if system == scopes[scope] and path.startswith(scope + '/'))
        probe_ids = set(games[offset:offset + limit])
        partition_info = {'scope': scope, 'offset': offset, 'limit': limit,
                          'scopeGames': len(games), 'catalogDigest': catalog_digest(catalog)}
    rows = {}
    exact = dict.fromkeys(rom_selectors)

    def remember(matched):
        rows.update(((row['system'], row['path']), row['image']) for row in matched)

    snapshots, _ = collect(catalog, scopes, {}, observe=remember)
    if partition_info is not None:
        snapshot = snapshots.get(partition_info['scope'])
        partition_info['gamelistDigest'] = snapshot['sha256'] if snapshot else None
    records, issues, matched = {}, {}, set()
    for snapshot in snapshots.values():
        records.update(snapshot['records'])
        issues.update(snapshot['issues'])
        matched.update(snapshot['users'])
    evidence = {}
    select_artwork(catalog, scopes, snapshots, (), records, issues,
                   evidence=evidence, probe_ids=probe_ids)
    if probe_ids is not None:
        records = {game_id: record for game_id, record in records.items() if game_id in probe_ids}
    shared = SharedMedia.from_index_data(
        catalog, {'version': 1, 'catalog': catalog_digest(catalog), 'issues': issues, 'records': records},
        [(scope, Path(scope)) for scope in snapshots], credit=CREDIT)

    scope_status = {}
    for scope in scopes:
        if scope in snapshots:
            scope_status[scope] = 'scanned'
        else:
            status = metadata(Path(scope) / 'gamelist.xml')['status']
            scope_status[scope] = 'unusable-or-scan-limit' if status == 'observed' else status
    counts, formats, statuses = Counter(), Counter(), Counter()
    literal_percent = 0
    examples, preferred_examples, selected = defaultdict(list), defaultdict(list), defaultdict(list)
    availability, preferred, kinds, available_kinds = Counter(), Counter(), Counter(), Counter()
    for game_id, (system, path) in sorted(catalog.targets.items()):
        scope = next((prefix + system for prefix in ROM_ROOTS
                      if prefix + system in requested and path.startswith(prefix + system + '/')), None)
        item = {'id': game_id, 'system': system, 'title': catalog.games[game_id]['title'],
                'romPath': path}
        status = None
        choice, attempts, ambiguous = evidence.get(game_id, (None, [], False))
        raw = rows.get((system, path))
        if raw:
            item['imageReference'] = raw[:4096]
            literal_percent += '%' in raw
        available = {attempt['kind'] for attempt in attempts
                     if attempt['cause'] == 'servable-signature'}
        item['usableArtworkKinds'] = sorted(available)
        if attempts:
            item['artworkAttempts'] = attempts
            available_kinds.update(available)
        if ambiguous:
            item['ambiguousRomStem'] = True
        if choice:
            item.update(artworkKind=choice['kind'], bytes=choice['bytes'], mime=choice['mime'])
            kinds[choice['kind']] += 1
            url = catalog.games[game_id]['art']
            item['route'] = url
            mapped = shared_route(urlsplit(url), shared)
            reason, status = ('servable-signature', 200) if mapped else ('route-unmapped', 404)
            native_status = 'available-signature'
        else:
            native_status = 'no-usable-candidate-in-audited-inputs'
            if scope is None:
                reason = 'outside-audited-scopes'
            elif scope not in scopes or (probe_ids is not None and game_id not in probe_ids):
                reason = 'outside-audit-partition' if partition_info else 'scope-count-limit'
            elif scope not in snapshots:
                reason = 'scope-' + scope_status[scope]
            elif 'ambiguousIdentity' in issues.get(game_id, ()):
                reason = 'duplicate-gamelist-path'
            elif attempts:
                unresolved = next((attempt['cause'] for attempt in attempts
                                   if attempt['cause'] in UNRESOLVED), None)
                reason = unresolved or attempts[-1]['cause']
                if not unresolved and 'reference' in attempts[-1]:
                    status = 404
            elif ambiguous:
                reason = 'ambiguous-rom-stem'
            elif game_id not in matched:
                reason = 'no-exact-gamelist-row'
            elif not raw:
                reason = 'missing-image-reference'
            else:
                reason = reference_issue('artwork', raw.removeprefix(scope + '/'), system=system) or 'route-unmapped'
            if (scope not in snapshots or (probe_ids is not None and game_id not in probe_ids)
                    or ambiguous or reason == 'duplicate-gamelist-path'
                    or reason in UNRESOLVED):
                native_status = 'unknown-or-ambiguous'
                status = None
        availability[native_status] += 1
        item['nativeAvailability'] = native_status
        if 'cover' in available:
            flat_status = 'available-signature'
        elif (scope not in snapshots or game_id not in evidence or game_id not in matched or ambiguous
              or any(attempt['kind'] == 'cover' and attempt['cause'] in UNRESOLVED
                     for attempt in attempts)):
            flat_status = 'unknown-or-ambiguous'
        elif choice:
            flat_status = 'missing-preferred-cover-with-native-fallback'
        else:
            flat_status = 'no-usable-cover-or-fallback-in-audited-inputs'
        preferred[flat_status] += 1
        item['preferredArtworkAvailability'] = flat_status
        item.update(cause=reason, expectedGetStatus=status)
        counts[reason] += 1
        if status is not None:
            statuses[status] += 1
        if item.get('mime'):
            formats[item['mime']] += 1
        if len(examples[reason]) < MAX_EXAMPLES:
            examples[reason].append(item)
        if len(preferred_examples[flat_status]) < MAX_EXAMPLES:
            preferred_examples[flat_status].append(item)
        if (system, path) in exact:
            exact[system, path] = item
        name = (system, item['title'])
        if name in selectors and len(selected[name]) < MAX_EXAMPLES:
            selected[name].append(item)

    return {'partition': partition_info, 'catalogGames': len(catalog.targets), 'matchedGames': len(matched),
            'requestedScopes': len(requested), 'scopeCounts': dict(Counter(scope_status.values())),
            'scopes': {scope: scope_status.get(scope, 'not-audited') for scope in requested},
            'nativeAvailability': dict(availability), 'selectedArtworkKinds': dict(kinds),
            'availableArtworkKinds': dict(available_kinds),
            'preferredArtworkAvailability': dict(preferred),
            'preferredArtworkExamples': dict(preferred_examples),
            'artworkMaxBytes': LIMITS['artwork'], 'counts': dict(counts), 'formats': dict(formats),
            'expectedGetStatuses': dict(statuses), 'formerlyRejectedLiteralPercentRefs': literal_percent, 'examples': dict(examples),
            'selected': [{'system': system, 'title': title, 'results': selected[system, title]}
                         for system, title in selectors],
            'selectedRoms': [
                {'system': system, 'romPath': path,
                 **(result or {'preferredArtworkAvailability': 'unknown-or-ambiguous',
                               'usableArtworkKinds': [], 'cause': 'no-exact-catalog-identity'})}
                for (system, path), result in exact.items()
            ],
            'limits': ('Fresh XML, exact media directory inventory and bounded file-header probes only. Status uses the installed route lookup '
                       'and opener. Live Host/Origin, transfer contention, delivery and browser decoding '
                       'are outside this socket-free check.')}


def read_catalog(database, key):
    path = database.resolve(strict=True)
    before = metadata(path)
    sidecars = [path.with_name(path.name + suffix) for suffix in ('-wal', '-shm', '-journal')]
    if (before['status'] != 'observed' or not 0 < before['stamp'][2] <= MAX_DATABASE
            or any(metadata(sidecar)['status'] != 'path-not-found' for sidecar in sidecars)):
        raise ValueError('Audit needs a quiet, regular catalog database without SQLite sidecars (128 MiB maximum)')
    catalog = Catalog(path, key, immutable=True)
    if (metadata(path) != before
            or any(metadata(sidecar)['status'] != 'path-not-found' for sidecar in sidecars)):
        raise ValueError('Catalog changed during audit setup')
    return catalog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--state-dir', required=True, type=Path)
    parser.add_argument('--select', action='append', nargs=2, default=[], metavar=('SYSTEM', 'EXACT_TITLE'))
    parser.add_argument('--select-rom', action='append', nargs=2, default=[],
                        metavar=('SYSTEM', 'EXACT_ROM_PATH'))
    parser.add_argument('--partition', nargs=3, metavar=('EXACT_SCOPE', 'OFFSET', 'LIMIT'),
                        help='Probe up to 500 catalog IDs in one exact ROM scope')
    args = parser.parse_args()
    if len(args.select) + len(args.select_rom) > MAX_SELECTED:
        parser.error(f'At most {MAX_SELECTED} selectors are supported')
    try:
        root = args.state_dir.absolute()
        key, _, _ = stable_file(root, 'catalog.key', 32)
        pin, _, _ = stable_file(root, MARKER, 64)
        if len(key) != 32 or pin != digest(key).encode('ascii'):
            raise ValueError('Invalid installed catalog key or trusted-share marker')
        partition = None
        if args.partition:
            scope, offset, limit = args.partition
            partition = scope, int(offset), int(limit)
        result = report(read_catalog(args.database, key), [tuple(pair) for pair in args.select],
                        partition=partition, rom_selectors=[tuple(pair) for pair in args.select_rom])
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()

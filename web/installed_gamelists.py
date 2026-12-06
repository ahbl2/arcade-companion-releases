"""Bounded startup projection over saved gamelists for active catalog paths."""
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from time import monotonic
from xml.etree.ElementTree import ParseError

from collect_native_evidence import MAX_ROWS, MAX_SECONDS, directory, gamelist, metadata, stable_file
from enrichment import ROM_ROOTS, identity, parse_gamelist, parts
from shared_media import (ARTWORK_GROUPS, MAX_INDEX, MediaRejected, SharedMedia, catalog_digest,
                          artwork_group, digest, encode, file_stamp, open_media, reference, stage_parsed)

CACHE = 'installed-gamelists-v1.json'
MAX_SCOPES = 128
MAX_TOTAL_XML = 64 * 1024 * 1024
MAX_TOTAL_ROWS = 30_000
CREDIT = 'Saved Recalbox gamelist'
USER_CREDIT = 'Saved Recalbox gamelist-userdata.ini'
USER_FILE = 'gamelist-userdata.ini'
MAX_USER_FILE = 4 * 1024 * 1024
MAX_TOTAL_USER_BYTES = 16 * 1024 * 1024
CACHE_VERSION = 5
MAX_ART_FILES = 100_000


def scoped_targets(catalog):
    return dict(sorted({root + system: system for system, path in catalog.targets.values()
                        if identity(system, path) for root in ROM_ROOTS
                        if path.startswith(root + system + '/')}.items()))


def parse_users(raw, targets, deadline):
    users, seen, duplicates = {}, set(), set()
    lines = raw.decode('utf-8-sig').removesuffix('\n').split('\n')
    for line_number, line in enumerate(lines, 1):
        if line_number > MAX_ROWS or monotonic() >= deadline or len(line) > 8192:
            raise ValueError('User data row, length or time budget reached')
        if not line.strip():
            continue
        filename, colon, payload = line.removesuffix('\r').partition(':')
        relative = parts(filename)
        if not colon or not relative or not payload.strip():
            raise ValueError('Invalid saved user data line')
        game_id = targets.get('/'.join(relative))
        if game_id is None:
            continue
        if game_id in seen:
            duplicates.add(game_id)
            continue
        seen.add(game_id)
        fields = {}
        for item in payload.split(','):
            key, equal, value = item.partition('=')
            key = key.strip()
            if not equal or not key or key in fields:
                # Withhold the whole ambiguous row, including legacy fallbacks.
                duplicates.add(game_id)
                break
            fields[key] = value.strip()
        else:
            users[game_id] = saved_fields(fields, userdata=True)
    for game_id in duplicates:
        users[game_id] = {}
    return users


def collect_users(catalog, scopes, prior):
    snapshots, stale = {}, set()
    deadline = monotonic() + MAX_SECONDS
    total = 0
    targets = {scope: {} for scope in scopes}
    for game_id, (system, path) in catalog.targets.items():
        for prefix in ROM_ROOTS:
            scope = prefix + system
            if scope in targets and path.startswith(scope + '/'):
                relative = path[len(scope) + 1:]
                if parts(relative):
                    group = targets[scope]
                    group[relative] = None if relative in group else game_id
                break
    for scope in scopes:
        root = Path(scope)
        source = root / USER_FILE
        old = prior.get(scope)
        try:
            observed = metadata(source)
            if old and observed == {'status': 'observed', 'stamp': tuple(old['stamp'])}:
                snapshots[scope] = old
                continue
            if (observed['status'] != 'observed' or monotonic() >= deadline
                    or total + observed['stamp'][2] > MAX_TOTAL_USER_BYTES):
                raise ValueError('Saved user data unavailable or budget reached')
            raw, stamp, _ = stable_file(root, USER_FILE, MAX_USER_FILE, allow_empty=True)
            total += len(raw)
            if stamp != observed['stamp'] or total > MAX_TOTAL_USER_BYTES:
                raise ValueError('Saved user data changed or budget reached')
            users = parse_users(raw, targets[scope], deadline)
            snapshots[scope] = {'stamp': list(stamp), 'sha256': digest(raw), 'users': users}
        except (OSError, ValueError):
            if old:
                snapshots[scope] = old
                stale.add(scope)
    for scope, snapshot in list(snapshots.items()):
        if scope not in stale and metadata(Path(scope) / USER_FILE) != {
                'status': 'observed', 'stamp': tuple(snapshot['stamp'])}:
            if scope in prior:
                snapshots[scope] = prior[scope]
                stale.add(scope)
            else:
                del snapshots[scope]
    return snapshots, stale


def saved_fields(row, *, userdata=False):
    values = {}
    favorite = row.get('favorite')
    if favorite in ('true', 'false', '1', '0'):
        values['cabinetFavorite'] = favorite in ('true', '1')
    count = row.get('playcount')
    if count and re.fullmatch(r'[0-9]{1,10}', count) and int(count) <= 2**31 - 1:
        values['playCount'] = int(count)
    if userdata:
        if row.get('hidden') in ('true', 'false'):
            values['cabinetHidden'] = row['hidden'] == 'true'
        elapsed = row.get('timeplayed')
        if elapsed and re.fullmatch(r'[0-9]{1,10}', elapsed) and int(elapsed) <= 2**31 - 1:
            values['timePlayed'] = int(elapsed)
    played = row.get('lastplayed')
    if played and re.fullmatch(r'[0-9]{8}T[0-9]{6}', played):
        try:
            # Preserve the saved clock value without assigning a timezone.
            value = datetime.strptime(played, '%Y%m%dT%H%M%S')
            if value.year > 1970:
                values['lastPlayed'] = value.isoformat()
        except ValueError:
            pass
    return values


def collect(catalog, scopes, previous, *, observe=None):
    prior = previous.get('scopes', {})
    snapshots, stale = {}, []
    deadline = monotonic() + MAX_SECONDS
    bytes_read = rows_read = 0
    exact = {target: game_id for game_id, target in catalog.targets.items()}

    for scope, system in scopes.items():
        root = Path(scope)
        source = root / 'gamelist.xml'
        old = prior.get(scope)
        try:
            observed = metadata(source)
            if (old and old.get('resolverVersion') == CACHE_VERSION
                    and observed == {'status': 'observed', 'stamp': tuple(old['stamp'])}):
                snapshots[scope] = old
                continue
            if (observed['status'] != 'observed' or monotonic() >= deadline
                    or bytes_read + observed['stamp'][2] > MAX_TOTAL_XML):
                raise ValueError('Gamelist unavailable or budget reached')
            raw, stamp, _ = gamelist(root)
            bytes_read += len(raw)
            if stamp != observed['stamp'] or bytes_read > MAX_TOTAL_XML:
                raise ValueError('Gamelist changed or budget reached')
            rows = []
            for row in parse_gamelist(system, scope, raw, evidence=True):
                rows_read += 1
                if len(rows) >= MAX_ROWS or rows_read > MAX_TOTAL_ROWS or monotonic() >= deadline:
                    raise ValueError('Gamelist row or time budget reached')
                rows.append(row)
            path_counts = Counter(row['path'] for row in rows)
            unique = [row for row in rows if path_counts[row['path']] == 1
                      and identity(system, row['path']) in exact
                      and row['path'].startswith(scope + '/')]
            stems = defaultdict(set)
            for path in path_counts:
                if identity(system, path) and path.startswith(scope + '/'):
                    stems[rom_stem(path)].add(path)
            collisions = sorted(stem for stem, paths in stems.items() if len(paths) > 1)
            sha = digest(raw)
            index = stage_parsed(catalog, [(system, scope, sha, unique)], exact_path=True)
            for path, count in path_counts.items():
                if count > 1 and (game_id := exact.get((system, path))):
                    index['issues'][game_id] = ['ambiguousIdentity']
            if metadata(source) != observed:
                raise ValueError('Gamelist changed after parsing')
            if observe:
                observe(unique)
            snapshots[scope] = {
                'stamp': list(stamp), 'sha256': sha, 'resolverVersion': CACHE_VERSION,
                'records': index['records'],
                'issues': index['issues'],
                'ambiguousStems': collisions,
                'users': {exact[system, row['path']]: saved_fields(row) for row in unique},
            }
        except (OSError, ValueError, ParseError, RecursionError):
            if old:
                snapshots[scope] = old
                stale.append(scope)

    # A writer may have replaced an earlier file while another scope was read.
    for scope, snapshot in list(snapshots.items()):
        if scope in stale:
            continue
        if metadata(Path(scope) / 'gamelist.xml') != {
                'status': 'observed', 'stamp': tuple(snapshot['stamp'])}:
            if scope in prior:
                snapshots[scope] = prior[scope]
                stale.append(scope)
            else:
                del snapshots[scope]
    return snapshots, stale


def rom_stem(path):
    return os.path.splitext(path.rsplit('/', 1)[-1])[0]


def artwork_files(root, folder, stems, budget, deadline):
    """Index only direct, literal names in a single allowlisted media directory."""
    found = defaultdict(list)
    if not stems:
        return found, None
    try:
        fd = directory(root / 'media' / folder)
        try:
            before = file_stamp(os.fstat(fd))
            with os.scandir(fd) as entries:
                for entry in entries:
                    budget[0] -= 1
                    if budget[0] < 0 or monotonic() >= deadline:
                        return {}, 'media-inventory-limit'
                    stem = rom_stem(entry.name)
                    if stem in stems:
                        relative = f'media/{folder}/{entry.name}'
                        if reference('artwork', relative):
                            found[stem].append(relative)
            if file_stamp(os.fstat(fd)) != before:
                return {}, 'media-directory-changed'
        finally:
            os.close(fd)
    except FileNotFoundError:
        return {}, None
    except OSError:
        return {}, 'media-directory-unreadable'
    return found, None


def select_artwork(catalog, scopes, snapshots, stale, records, issues, *, evidence=None, probe_ids=None):
    """Resolve artwork once per startup, independently of the cached XML projection."""
    from errno import EACCES, ELOOP, ENOENT, ENOTDIR

    targets = defaultdict(list)
    for game_id, (system, path) in catalog.targets.items():
        for prefix in ROM_ROOTS:
            scope = prefix + system
            if scope in snapshots and path.startswith(scope + '/'):
                targets[scope].append((game_id, rom_stem(path)))
                break
    deadline = monotonic() + MAX_SECONDS
    budget = [MAX_ART_FILES]
    fallbacks = {}
    for scope in scopes:
        if scope not in snapshots:
            continue
        snapshot = snapshots[scope]
        root = Path(scope)
        counts = Counter(stem for _, stem in targets[scope])
        ambiguous = set(snapshot.get('ambiguousStems', ()))
        eligible = {stem for stem, count in counts.items() if count == 1 and stem not in ambiguous}
        if scope in stale:
            eligible.clear()
        found, incomplete = {}, {}
        for group, folders in ARTWORK_GROUPS:
            for folder in folders:
                found[folder], problem = artwork_files(root, folder, eligible, budget, deadline)
                if problem:
                    incomplete[folder] = problem
        for game_id, stem in targets[scope]:
            if probe_ids is not None and game_id not in probe_ids:
                continue
            record = records.get(game_id, {}).copy()
            indexed = record.pop('artwork', None)
            if game_id in records:
                records[game_id] = record
            if 'ambiguousIdentity' in issues.get(game_id, ()):
                continue
            attempts = []
            selected = None
            usable = []
            explicit = indexed[0][1] if indexed else None
            explicit_group = artwork_group(scopes[scope], explicit) if explicit else None
            screenshot = record.get('screenshot')
            for group, folders in ARTWORK_GROUPS:
                candidates = [explicit] if explicit_group == group else []
                if group == 'screenshot' and screenshot and screenshot[0][1] not in candidates:
                    candidates.append(screenshot[0][1])
                for folder in folders:
                    inferred = found[folder].get(stem, ())
                    if folder in incomplete:
                        attempts.append({'kind': group, 'cause': incomplete[folder]})
                    elif len(inferred) > 1:
                        attempts.append({'kind': group, 'cause': 'ambiguous-media-stem'})
                    else:
                        candidates.extend(inferred)
                for relative in dict.fromkeys(candidates):
                    if monotonic() >= deadline:
                        attempts.append({'kind': group, 'cause': 'file-probe-time-limit'})
                        break
                    item = {'kind': group, 'reference': relative}
                    attempts.append(item)
                    try:
                        with open_media(root, relative, 'artwork') as (_, size, mime):
                            item.update(cause='servable-signature', bytes=size, mime=mime)
                        if not selected:
                            selected = item
                            records[game_id] = record
                            record['artwork'] = [(scope, relative), [snapshot['sha256']]]
                        usable.append((root, relative))
                    except MediaRejected as error:
                        item.update(cause=error.reason, bytes=error.size, mime=error.mime)
                    except OSError as error:
                        item['cause'] = {ENOENT: 'exact-file-missing', ELOOP: 'symlink',
                                         ENOTDIR: 'parent-not-directory-or-link',
                                         EACCES: 'permission-denied'}.get(error.errno, 'file-open-error')
            if len(usable) > 1:
                fallbacks[game_id] = usable[1:]
            if evidence is not None:
                evidence[game_id] = (selected, attempts, counts[stem] > 1 or stem in ambiguous)

    return fallbacks


def read_cache(state, fingerprint):
    try:
        with os.fdopen(state.open_file(CACHE, os.O_RDONLY), 'rb') as stream:
            raw = stream.read(MAX_INDEX + 1)
        pin, _, payload = raw.partition(b'\n')
        if len(raw) <= MAX_INDEX and pin == digest(payload).encode('ascii'):
            candidate = json.loads(payload)
            if candidate['catalog'] == fingerprint and candidate['version'] in (1, 2, 4, CACHE_VERSION):
                return candidate
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return {}


def load(catalog, state, *, cache_only=False):
    scopes = scoped_targets(catalog)
    requested = len(scopes)
    scopes = dict(sorted(scopes.items())[:MAX_SCOPES])
    fingerprint = catalog_digest(catalog)
    if cache_only:
        previous = read_cache(state, fingerprint)
        try:
            snapshots = {key: value for key, value in previous.get('scopes', {}).items()
                         if key in scopes and value['resolverVersion'] == CACHE_VERSION}
            userdata = {key: value for key, value in previous.get('userdata', {}).items()
                        if key in scopes and previous['version'] == CACHE_VERSION}
            return project(catalog, scopes, requested, fingerprint, snapshots, userdata,
                           stale=set(snapshots), stale_users=set(userdata), cache_only=True)
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            return project(catalog, scopes, requested, fingerprint, {}, {},
                           stale=set(), stale_users=set(), cache_only=True)

    with state.lock(CACHE + '.lock'):
        previous = read_cache(state, fingerprint)
        snapshots, stale = collect(catalog, scopes, previous)
        userdata, stale_users = collect_users(catalog, scopes, previous.get('userdata', {}))
        cache = {'version': CACHE_VERSION, 'catalog': fingerprint, 'scopes': snapshots, 'userdata': userdata}
        if (snapshots or userdata) and cache != previous:
            payload = encode(cache)
            raw = digest(payload).encode('ascii') + b'\n' + payload
            if len(raw) <= MAX_INDEX:
                try:
                    state.publish(CACHE, raw, replace=True)
                except OSError as error:
                    print(f'Saved gamelist cache write failed: {error.strerror}', file=sys.stderr)
    return project(catalog, scopes, requested, fingerprint, snapshots, userdata,
                   stale=stale, stale_users=stale_users)



def cached_users(catalog, users):
    normalized = {}
    for game_id, row in users.items():
        if game_id not in catalog.games or not isinstance(row, dict):
            raise ValueError('Invalid cached user data')
        fields = {}
        for key, value in row.items():
            if key in ('cabinetFavorite', 'cabinetHidden') and type(value) is bool:
                fields[key] = value
            elif key in ('playCount', 'timePlayed') and type(value) is int and 0 <= value <= 2**31 - 1:
                fields[key] = value
            elif key == 'lastPlayed' and isinstance(value, str) and re.fullmatch(
                    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}', value):
                fields[key] = value
            else:
                raise ValueError('Invalid cached user field')
        normalized[game_id] = fields
    return normalized


def project(catalog, scopes, requested, fingerprint, snapshots, userdata, *,
            stale, stale_users, cache_only=False):
    records, issues, users = {}, {}, {}
    for snapshot in snapshots.values():
        records.update(snapshot['records'])
        issues.update(snapshot['issues'])
        users.update(snapshot['users'])
    sidecar_users = {}
    for snapshot in userdata.values():
        sidecar_users.update(snapshot['users'])
    users.update(sidecar_users)
    if cache_only:
        # Cache files preserve explicit gamelist references. Inferred artwork
        # requires the separately authorized native inventory.
        users = cached_users(catalog, users)
        if any(game_id not in catalog.games or not isinstance(values, list)
               or not all(isinstance(value, str) for value in values)
               for game_id, values in issues.items()):
            raise ValueError('Invalid cached gamelist issues')
        fallbacks = {}
    else:
        fallbacks = select_artwork(catalog, scopes, snapshots, stale, records, issues)
    artwork = {game_id: record['artwork'][0] for game_id, record in records.items()
               if 'artwork' in record}
    fallback_refs = {game_id: [relative for _, relative in entries]
                     for game_id, entries in fallbacks.items()}
    for game in catalog.games.values():
        game.update(art=None, artCredit=None)
        for field in ('artKind', 'artFallbacks', 'artFallbackKinds'):
            game.pop(field, None)
    shared = SharedMedia.from_index_data(
        catalog, {'version': 1, 'catalog': fingerprint, 'issues': issues, 'records': records},
        [(scope, Path(scope)) for scope in snapshots], credit=CREDIT, artwork_fallbacks=fallbacks)

    catalog.history = []
    for game_id, game in catalog.games.items():
        fields = users.get(game_id, {})
        game['cabinetFavorite'] = None
        game.update(fields)
        if played := fields.get('lastPlayed'):
            catalog.history.append({'game': game, 'receipt': played,
                                    'source': USER_CREDIT if game_id in sidecar_users else CREDIT})
    catalog.history.sort(key=lambda entry: (entry['receipt'], entry['game']['id']), reverse=True)
    catalog.saved_native = {
        'cacheOnly': cache_only,
        'generation': digest(encode([fingerprint, {key: value['sha256']
                                                  for key, value in snapshots.items()},
                                     {key: value['sha256'] for key, value in userdata.items()}, artwork, fallback_refs])),
        'coverage': 'partial',
        'matchedGames': len({game_id for snapshot in snapshots.values() for game_id in snapshot['users']}),
        'userdataMatchedGames': len(sidecar_users),
        'userdataReadableScopes': len(userdata) - len(stale_users),
        'userdataStaleScopes': len(stale_users),
        'readableScopes': len(snapshots) - len(stale),
        'staleScopes': len(stale),
        'requestedScopes': requested,
        'favoriteDataAvailable': any('cabinetFavorite' in row for row in users.values()),
        'historyDataAvailable': bool(catalog.history),
    }
    return shared

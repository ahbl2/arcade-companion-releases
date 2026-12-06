"""Offline projection of a pinned Companion fixture and exported gamelists."""

import json
import os
import re
import stat
from copy import copy
from datetime import datetime
from types import SimpleNamespace
from xml.etree.ElementTree import ParseError

from catalog import opaque_id
from enrichment import MAX_XML, clean, identity, parse_gamelist
from shared_media import DIGEST, MAX_INDEX, SharedMedia, digest, file_stamp

TOKEN = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
UTC = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_stable(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= limit, 'Expected a bounded regular export file')
        raw = stream.read(limit + 1)
        require(len(raw) == info.st_size and file_stamp(info) == file_stamp(os.fstat(stream.fileno()))
                == file_stamp(path.lstat()), 'Export changed during read')
    return raw


def read_pinned(path, expected, limit):
    raw = read_stable(path, limit)
    require(digest(raw) == expected, 'Export SHA-256 mismatch')
    return raw


def identifier(value):
    require(isinstance(value, str) and TOKEN.fullmatch(value), 'Invalid fixture identifier')
    return value


def label(value):
    require(isinstance(value, str) and value and clean(value) == value, 'Invalid fixture label')
    return value


def unique_rows(rows, key):
    require(isinstance(rows, list), 'Expected a fixture array')
    items = {}
    for row in rows:
        require(isinstance(row, dict), 'Expected a fixture object')
        name = key(row)
        require(name not in items, 'Duplicate fixture identity')
        items[name] = row
    return items


def target(row):
    result = identity(row.get('system'), row.get('path'))
    require(result is not None, 'Invalid fixture game identity')
    return result


def boolean(row, key):
    value = row.get(key)
    require(type(value) is bool, 'Expected boolean ' + key)
    return value


def number(row, key, minimum):
    value = row.get(key)
    require(value is None or type(value) is int and value >= minimum, 'Invalid ' + key)
    return value


def played_at(value):
    if value is not None:
        require(isinstance(value, str) and UTC.fullmatch(value), 'Expected UTC lastPlayed')
        datetime.fromisoformat(value)
    return value


def genres_from(rows):
    genres = unique_rows(rows, lambda row: identifier(row.get('id')))
    for genre_id, genre in genres.items():
        label(genre.get('label'))
        visited = {genre_id}
        parent = genre.get('parentId')
        while parent is not None:
            identifier(parent)
            require(parent in genres and parent not in visited, 'Unknown or cyclic genre parent')
            visited.add(parent)
            parent = genres[parent].get('parentId')
    return [{'id': key, 'label': row['label'], 'parentId': row.get('parentId')}
            for key, row in genres.items()]


def project(catalog, key, config, generation, exports, roots=(), user_data=None, parsed=None):
    require(isinstance(config, dict) and type(config.get('version')) is int
            and config['version'] in (1, 2), 'Unsupported native fixture version')
    systems = unique_rows(config['systems'], lambda row: identifier(row.get('id')))
    for system, row in systems.items():
        require(re.fullmatch(r'[a-z0-9_-]+', system), 'Invalid system ID')
        label(row.get('label'))
        boolean(row, 'visible')
    genres = genres_from(config['genres'])
    genre_names = {row['id']: row['label'] for row in genres}
    membership = unique_rows(config['games'], target)
    user_rows = {} if user_data is None else user_data
    require(user_rows.keys() <= membership.keys(), 'User data references an inactive game')
    collections = unique_rows(config['collections'], lambda row: identifier(row.get('id')))

    metadata = {}
    outside_membership = 0
    if parsed is None:
        parsed = parsed_exports(exports)
    for system, scope, _, rows in parsed:
        require(system in systems and scope.rsplit('/', 1)[-1] == system,
                'Unknown or inconsistent gamelist system scope')
        for row in rows:
            exact = identity(system, row['path'])
            if exact not in membership:
                outside_membership += 1
                continue
            require(exact not in metadata and clean(row['name']), 'Duplicate or invalid active gamelist entry')
            metadata[exact] = row

    games, targets, history = {}, {}, []
    visible_ids = {}
    favorite_known = history_known = False
    for exact, facts in membership.items():
        system, path = exact
        require(system in systems and exact in metadata, 'Active identity missing system or gamelist entry')
        row = metadata[exact]
        xml_genre = (row['genreid'] or '').strip() or None
        genre_id = facts.get('genreId', xml_genre)
        require(xml_genre is None or genre_id == xml_genre, 'Fixture and gamelist genre ID conflict')
        if genre_id is not None:
            require(identifier(genre_id) in genre_names, 'Unknown game genre ID')
        if config['version'] == 2:
            require(not facts.keys() & USER_FIELDS, 'Version 2 requires separate user data')
            user = user_rows.get(exact, {})
            visible = boolean(facts, 'visible')
        else:
            user = facts
            visible = True
        favorite = boolean(user, 'favorite') if 'favorite' in user else None
        last_played = played_at(user.get('lastPlayed'))
        play_count = number(user, 'playCount', 0)
        raw_players = (row['players'] or '').strip()
        player_range = re.fullmatch(r'([1-9][0-9]{0,2})(?:-([1-9][0-9]{0,2}))?', raw_players)
        players = number(facts, 'players', 1)
        if 'players' not in facts and player_range:
            minimum = int(player_range[1])
            maximum = int(player_range[2] or player_range[1])
            if minimum <= maximum:
                players = maximum
        raw_rating = (row['rating'] or '').strip()
        xml_rating = float(raw_rating) if re.fullmatch(r'[01](?:\.[0-9]{1,16})?', raw_rating) else None
        if xml_rating is not None and xml_rating > 1:
            xml_rating = None
        rating = facts.get('rating', xml_rating)
        require(rating is None or type(rating) in (int, float) and 0 <= rating <= 1, 'Invalid rating')
        if not visible or not systems[system]['visible']:
            continue
        game_id = opaque_id(key, path)
        require(game_id not in targets, 'Duplicate opaque game ID')
        visible_ids[exact] = game_id
        targets[game_id] = exact
        game = games[game_id] = {
            'id': game_id, 'title': clean(row['name']), 'system': system,
            'genreId': genre_id, 'genre': genre_names.get(genre_id, clean(row['genre'])),
            'exportGenreLabel': clean(row['genre']), 'players': players,
            'year': None, 'publisher': '', 'developer': '', 'description': '',
            'descriptionSource': None, 'rating': rating, 'cabinetFavorite': favorite,
            'playCount': play_count, 'lastPlayed': last_played, 'art': None, 'artCredit': None,
        }
        if config['version'] == 2:
            game['cabinetHidden'] = user.get('hidden')
        favorite_known |= favorite is not None
        history_known |= 'lastPlayed' in user
        if last_played:
            history.append({'game': game, 'receipt': last_played, 'source': 'Native library export'})

    members, collection_list = {}, []
    for collection_id, row in collections.items():
        name = label(row.get('label'))
        kind = identifier(row.get('kind'))
        enabled = boolean(row, 'enabled')
        exact_members = unique_rows(row.get('members'), target)
        require(exact_members.keys() <= membership.keys(), 'Collection references an inactive game')
        if enabled:
            ids = members[collection_id] = tuple(visible_ids[item] for item in exact_members if item in visible_ids)
            collection_list.append({'id': collection_id, 'label': name, 'kind': kind, 'count': len(ids)})

    # Rejoin supplemental evidence only by exact identity. Rebuild all public
    # structures so removals cannot leave stale routes, collections or history.
    old_ids = {exact: game_id for game_id, exact in catalog.targets.items()}
    supplemental = {name: {} for name in ('controls', 'tips', 'manuals', 'moves', 'guides', 'assets')}
    for game_id, exact in targets.items():
        previous = old_ids.get(exact)
        for name in supplemental:
            asset_id = 'moves/' + previous if previous and name == 'assets' else previous
            source = getattr(catalog, name)
            if asset_id in source:
                dest = 'moves/' + game_id if name == 'assets' else game_id
                supplemental[name][dest] = source[asset_id]

    # Stage the existing allowlisted shared-media resolver against the new
    # identities before publishing the projection.
    staged = SimpleNamespace(games=games, targets=targets)
    shared = SharedMedia.from_parsed_exports(staged, parsed, roots)
    names = {system: row['label'] for system, row in systems.items() if row['visible']}
    catalog.games, catalog.targets = games, targets
    for name, values in supplemental.items():
        setattr(catalog, name, values)
    catalog.ordered = sorted(games.values(), key=lambda g: (g['title'].casefold(), g['id']))
    catalog.history = sorted(history, key=lambda entry: entry['receipt'], reverse=True)
    catalog.native = {
        'generation': generation, 'systemNames': names, 'systemOrder': list(names),
        'genreDefinitions': genres, 'collections': collection_list, 'members': members,
        'favoriteDataAvailable': favorite_known, 'historyDataAvailable': history_known,
    }
    return shared, {'outsideMembership': outside_membership,
                    'visibleGames': len(games), 'hiddenGames': len(membership) - len(games),
                    'enabledCollections': len(collection_list)}


USER_FIELDS = {'favorite', 'hidden', 'lastPlayed', 'playCount'}
SECTIONS = {'systems', 'genres', 'games', 'collections', 'exports', 'userData'}
REQUIRED_SECTIONS = SECTIONS - {'userData'}


def parsed_exports(exports):
    return [(system, scope, digest(raw), tuple(parse_gamelist(system, scope, raw)))
            for system, scope, raw in exports]


def read_document(path, expected):
    raw = read_pinned(path, expected, MAX_INDEX)
    document = json.loads(raw, object_pairs_hook=unique_object)
    require(isinstance(document, dict), 'Expected a snapshot object')
    return document, digest(raw)


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), 'Duplicate snapshot object key')
    return result


def sibling(row, suffix):
    filename = row.get('file')
    require(isinstance(filename, str) and re.fullmatch(r'[A-Za-z0-9_.-]+\.' + suffix, filename),
            'Expected a sibling ' + suffix + ' export filename')
    return filename


def read_user_data(path, descriptor):
    require(isinstance(descriptor, dict), 'Invalid user data descriptor')
    document, pin = read_document(path / sibling(descriptor, 'json'), descriptor.get('sha256'))
    require(document.keys() == {'format', 'source', 'games'}
            and document['format'] == 'companion-user-data-v1', 'Unsupported user data format')
    label(document['source'])
    rows = unique_rows(document['games'], target)
    for row in rows.values():
        fields = row.keys() - {'system', 'path'}
        require(fields and fields <= USER_FIELDS, 'Invalid user data fields')
        for field in fields & {'hidden', 'favorite'}:
            boolean(row, field)
        if 'playCount' in fields:
            require(number(row, 'playCount', 0) is not None, 'Expected a nonnegative playCount')
        played_at(row.get('lastPlayed'))
    return rows, {'sha256': pin, 'source': document['source']}


def refresh_descriptor(path):
    data = json.loads(read_stable(path, 4096), object_pairs_hook=unique_object)
    require(isinstance(data, dict) and 'delta' in data and data.keys() <= {'delta', 'approvals'},
            'Invalid native refresh descriptor')
    pins = {}
    for kind, item in data.items():
        require(isinstance(item, dict) and item.keys() == {'file', 'sha256'}
                and isinstance(item['sha256'], str) and DIGEST.fullmatch(item['sha256']),
                'Invalid native refresh pin')
        pins[kind] = path.parent / sibling(item, 'json'), item['sha256']
    return pins


def export_identities(system, scope, rows):
    identities = set()
    for row in rows:
        exact = identity(system, row['path'])
        require(exact and exact[1].startswith(scope + '/') and exact not in identities,
                'Invalid or duplicate refresh game identity')
        require(all(row[tag] != '\x00' for tag in ('image', 'screenshot', 'video', 'manual', 'maps', 'tips')),
                'Malformed refresh media field')
        identities.add(exact)
    return identities


def reconcile(catalog, key, snapshots, roots=(), *, refresh=None):
    """Stage a pinned base and ordered deltas at startup. Return a new projection."""
    config, generation = {}, None
    cached_exports = {}
    cached_user, user_provenance = None, None
    inputs = [(fixture, expected, False) for fixture, expected in snapshots]
    if refresh is not None:
        inputs.append((*refresh, True))
    for fixture, expected, refreshing in inputs:
        document, next_generation = read_document(fixture, expected)
        directory = fixture.parent
        if refreshing:
            require(generation is not None and document.keys() == {'version', 'parent', 'exports'},
                    'Native refresh requires an exports-only delta against the startup generation')
        if generation is None:
            require(REQUIRED_SECTIONS <= document.keys(), 'Incomplete base snapshot')
            require('parent' not in document, 'Expected a base snapshot')
            config = document
        else:
            require(config['version'] == 2 and type(document.get('version')) is int
                    and document['version'] == 2, 'Deltas require fixture version 2')
            require(document.get('parent') == generation, 'Snapshot parent SHA-256 mismatch')
            changes = document.keys() & SECTIONS
            require(changes and document.keys() <= SECTIONS | {'version', 'parent'},
                    'Invalid delta sections')
            config = {**config, **{name: document[name] for name in changes}}
        require(type(config.get('version')) is int and config['version'] in (1, 2),
                'Unsupported native fixture version')
        require(config['version'] == 2 or 'userData' not in config,
                'Separate user data requires fixture version 2')
        if 'exports' in document:
            require(isinstance(config['exports'], list), 'Expected fixture exports')
            next_exports = {}
            for row in config['exports']:
                require(isinstance(row, dict) and isinstance(row.get('system'), str)
                        and isinstance(row.get('scope'), str), 'Invalid gamelist export descriptor')
                filename = sibling(row, 'xml')
                system, scope, pin = row['system'], row['scope'], row.get('sha256')
                require(isinstance(pin, str) and re.fullmatch(r'[0-9a-f]{64}', pin), 'Invalid export SHA-256')
                require((system, scope) not in next_exports, 'Duplicate gamelist export scope')
                previous = cached_exports.get((system, scope))
                if refreshing:
                    require(previous is not None, 'Refresh added an unreviewed export scope')
                    raw = read_pinned(directory / filename, pin, MAX_XML)
                    try:
                        rows = tuple(parse_gamelist(system, scope, raw, evidence=True))
                    except ParseError as error:
                        raise ValueError('Malformed refresh gamelist') from error
                    require(export_identities(system, scope, rows)
                            == {identity(system, row['path']) for row in previous[3]},
                            'Refresh changed scoped game rows')
                    entry = system, scope, pin, rows
                elif previous is not None and previous[2] == pin:
                    entry = previous
                else:
                    raw = read_pinned(directory / filename, pin, MAX_XML)
                    entry = parsed_exports([(system, scope, raw)])[0]
                next_exports[(system, scope)] = entry
            if refreshing:
                require(next_exports.keys() == cached_exports.keys(), 'Refresh omitted an export scope')
            cached_exports = next_exports
        if 'userData' in document:
            descriptor = document['userData']
            cached_user, user_provenance = (read_user_data(directory, descriptor)
                                            if descriptor is not None else (None, None))
        staged = copy(catalog)
        shared, report = project(staged, key, config, next_generation, (), roots, cached_user,
                                 tuple(cached_exports.values()))
        if user_provenance is not None:
            report['userData'] = user_provenance
        generation = next_generation
    require(generation is not None, 'Expected at least one pinned snapshot')
    return staged, shared, report


def load(catalog, key, fixture, expected, roots=()):
    staged, shared, report = reconcile(catalog, key, [(fixture, expected)], roots)
    catalog.__dict__.update(staged.__dict__)
    return shared, report

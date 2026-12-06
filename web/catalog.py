"""Read-only catalog projection and exact-title archived evidence."""
import hashlib
import hmac
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import moves

ROOT = Path(__file__).resolve().parent


def resolve_lcd_root(web_root):
    """Resolve the unified namespace or preserve the original sibling checkout layout."""
    web_root = Path(web_root)
    unified = web_root.parent / 'lcd'
    return unified if unified.is_dir() else web_root.parent / 'arcade-control-assistant'


SIBLING = resolve_lcd_root(ROOT)
PILOTS = {
    'mk3': ('B156 • MK3', 'Operator reported all six gameplay buttons correct (B152).',
            'The third Mortal Kombat pairs six-button combat with a dedicated Run button.'),
    'umk3': ('B157 • UMK3', 'Native diagnostic validated both panels. Physical gameplay confirmation pending.',
             'Ultimate Mortal Kombat 3 expands the roster and retains the six-button panel layout.'),
}
TIPS = {
    '1943': ('Capcom 1943 instruction manual, via sibling verified_guidance.py',
             'Overlap planes in co-op to share energy.', 'Shoot POW icons to cycle weapons before collecting them.'),
    'bublbobl': ('Romstar/Taito Bubble Bobble instruction manual, via sibling verified_guidance.py',
                 'Jump onto bubbles to reach higher platforms.', 'Pop trapped enemies and collect their bonuses.'),
    'joust': ('Williams Joust instruction manual, via sibling verified_guidance.py',
              'Approach from above in a clash.', 'Collect dropped eggs before another rider hatches.'),
}
SYSTEMS = {'fbneo': 'FinalBurn Neo', 'mame': 'MAME', 'neogeo': 'Neo Geo',
           'nes': 'NES', 'snes': 'Super Nintendo', 'megadrive': 'Mega Drive',
           'gba': 'Game Boy Advance', 'gb': 'Game Boy', 'gbc': 'Game Boy Color',
           'psx': 'PlayStation', 'n64': 'Nintendo 64', 'naomi': 'Naomi', 'dreamcast': 'Dreamcast',
           '2048': '2048', '3do': '3DO', 'amiga1200': 'Amiga 1200', 'amiga600': 'Amiga 600',
           'amigacd32': 'Amiga CD32', 'amstradcpc': 'Amstrad CPC', 'apple2': 'Apple II',
           'apple2gs': 'Apple IIGS', 'atari2600': 'Atari 2600', 'atari5200': 'Atari 5200',
           'atari7800': 'Atari 7800', 'atari800': 'Atari 8-bit', 'atarist': 'Atari ST',
           'atomiswave': 'Atomiswave', 'c64': 'Commodore 64', 'caesar3': 'Caesar III',
           'cavestory': 'Cave Story', 'channelf': 'Fairchild Channel F', 'colecovision': 'ColecoVision',
           'daphne': 'Daphne', 'dinothawr': 'Dinothawr', 'doom': 'Doom', 'fds': 'Famicom Disk System',
           'gamegear': 'Game Gear', 'gong': 'Gong', 'gw': 'Game & Watch', 'gx4000': 'Amstrad GX4000',
           'intellivision': 'Intellivision', 'lynx': 'Atari Lynx', 'mastersystem': 'Master System',
           'mrboom': 'Mr. Boom', 'msx1': 'MSX', 'msx2': 'MSX2', 'ngp': 'Neo Geo Pocket',
           'ngpc': 'Neo Geo Pocket Color', 'openbor': 'OpenBOR', 'oricatmos': 'Oric Atmos',
           'p2000t': 'Philips P2000T', 'pcengine': 'PC Engine', 'pcenginecd': 'PC Engine CD',
           'pokemini': 'Pokémon Mini', 'princeofpersia': 'Prince of Persia', 'psp': 'PlayStation Portable',
           'quake': 'Quake', 'quake2': 'Quake II', 'rickdangerous': 'Rick Dangerous',
           'scummvm': 'ScummVM', 'sega32x': 'Sega 32X', 'segacd': 'Sega CD', 'sg1000': 'Sega SG-1000',
           'solarus': 'Solarus', 'supergrafx': 'SuperGrafx', 'supervision': 'Watara Supervision',
           'thomson': 'Thomson', 'tic80': 'TIC-80', 'uzebox': 'Uzebox', 'vectrex': 'Vectrex',
           'vg5000': 'Philips VG5000', 'videopacplus': 'Videopac+', 'virtualboy': 'Virtual Boy',
           'wasm4': 'WASM-4', 'wolfenstein3d': 'Wolfenstein 3D', 'wswan': 'WonderSwan',
           'wswanc': 'WonderSwan Color', 'x68000': 'Sharp X68000', 'zxspectrum': 'ZX Spectrum'}
MEDIA = {'png': 'image/png', 'jpg': 'image/jpeg', 'webp': 'image/webp'}


def text(value):
    # Metadata is untrusted. Drop filesystem-like values even in textual fields.
    if not isinstance(value, str) or value.lstrip().startswith(('/', '\\', 'file:')):
        return ''
    return re.sub(r'/recalbox/[^\s<>"]+|/roms/[^\s<>"]+', '[cabinet path]', value).strip()


def media_entry(root, game_id, manifest):
    entry = manifest.get(game_id, {})
    for extension, mime in MEDIA.items():
        path = root / f'{game_id}.{extension}'
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 8 * 1024 * 1024:
            credit = text(entry.get('credit'))
            if credit:
                return path, mime, credit
    return None


def opaque_id(key, path):
    return hmac.new(key, path.encode(), 'sha256').hexdigest()[:32]


class Catalog:
    def __init__(self, database, key, media=None, archive=None, *, immutable=False):
        self.native = None
        self.saved_native = None
        self.games = {}
        self.targets = {}
        self.assets = {}
        self.history = []
        self.guides = {}
        self.manuals = {}
        self.moves = {}
        manifest = json.loads((media / 'credits.json').read_text()) if media and (media / 'credits.json').is_file() else {}
        proposals = {}
        if archive:
            expected = '341189eb4c543532ffe56feeabacdf3ea17f3f04a9b5399279681854498594f2'
            raw = (archive / 'profile-remap-proposals-b69.json').read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError('Archived control proposals failed integrity check')
            proposals = json.loads(raw)
        uri = Path(database).resolve().as_uri() + '?mode=ro'
        if immutable:
            uri += '&immutable=1'
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            for row in conn.execute('SELECT path, system, title, players, metadata FROM game WHERE active=1'):
                path = row['path']
                game_id = opaque_id(key, path)
                if game_id in self.targets:
                    raise ValueError('Duplicate opaque catalog ID')
                meta = json.loads(row['metadata'])
                genre = text(meta.get('genre')).split(' / ')[0].split('-')[0].strip()
                if genre.casefold() in ('unknown', 'none', 'n/a'):
                    genre = ''
                rating = meta.get('rating')
                game = {
                    'id': game_id, 'title': text(row['title']) or 'Untitled',
                    'system': text(row['system']), 'genre': genre,
                    'players': row['players'] if type(row['players']) is int and row['players'] > 0 else None,
                    'year': meta.get('year') if type(meta.get('year')) is int and 1900 <= meta['year'] <= 2100 else None,
                    'publisher': text(meta.get('publisher')), 'developer': text(meta.get('developer')),
                    'description': text(meta.get('description') or meta.get('desc')),
                    'rating': rating if type(rating) in (float, int) and 0 < rating <= 1 else None,
                    'cabinetFavorite': meta.get('favorite') is True,
                    'art': None, 'artCredit': None, 'descriptionSource': 'Cabinet catalog snapshot',
                }
                if media and (asset := media_entry(media, game_id, manifest)):
                    self.assets[game_id] = asset[:2]
                    game['art'] = f'/art/{game_id}'
                    game['artCredit'] = asset[2]
                self.games[game_id] = game
                self.targets[game_id] = (row['system'], path)
            self.controls = self.notes(conn, 'assertion', 'core, player, slot, action, status, source')
            self.tips = self.notes(conn, 'instruction', 'core, kind, text, status, source')
            self.geometry = [dict(row) for row in conn.execute(
                'SELECT player,slot,color,x,y FROM calibration WHERE verified=1 ORDER BY player,slot')]
            self.apply_archive(proposals, archive)
        self.ordered = sorted(self.games.values(), key=lambda g: (g['title'].casefold(), g['id']))
        self.history.sort(key=lambda g: g['receipt'], reverse=True)

    def notes(self, conn, table, fields):
        ids = {target[1]: game_id for game_id, target in self.targets.items()}
        result = {}
        for row in conn.execute(f'SELECT e.path, {fields} FROM {table} e JOIN game g ON g.path=e.path WHERE g.active=1 ORDER BY e.path, e.core, e.source'):
            note = {k: text(row[k]) if isinstance(row[k], str) else row[k] for k in row.keys() if k != 'path'}
            result.setdefault(ids[row['path']], []).append(note)
        return result

    def apply_archive(self, proposals, archive):
        if not archive:
            return
        source = archive.parent / 'research/MAME_SupportFiles/command.dat/command.dat'
        move_index = moves.load(source)
        for game_id, (system, path) in self.targets.items():
            if system != 'fbneo':
                continue
            name = Path(path).stem
            if path != f'/recalbox/share/roms/fbneo/{name}.zip':
                continue
            if name in TIPS:
                self.manuals[game_id] = {
                    '1943': ['Capcom instruction manual', 'https://arcarc.xmission.com/archive/PDF_Arcade_Manuals_and_Schematics/1943_The_Battle_of_Midway_Instruction_Manual.pdf#page=3'],
                    'bublbobl': ['Romstar/Taito instruction manual', 'https://crazykong.com/manuals/BubbleBobble.man.pdf'],
                    'joust': ['Williams instruction manual', 'https://www.seanriddle.com/joust.html'],
                }[name]
                source, *tips = TIPS[name]
                self.tips.setdefault(game_id, []).extend(
                    {'core': 'fbneo', 'kind': 'tip', 'text': tip, 'status': 'documented mechanic', 'source': source}
                    for tip in tips)
            if name in PILOTS:
                receipt, scope, description = PILOTS[name]
                filename = 'live-rotation-b156.json' if name == 'mk3' else 'live-umk3-b157.json'
                evidence = json.loads((archive / filename).read_text())
                if not {'Action=rungame', 'SystemId=fbneo', 'ActionData=' + path} <= set(evidence['game_state']):
                    continue
                if name == 'mk3':
                    self.manuals[game_id] = ['Midway operation manual', 'https://www.arcade-museum.com/manuals-videogames/M/Mortal_Kombat_3_Operation_Manual_1640039101_Mar_1995.pdf']
                self.moves[game_id] = move_index.get(name, [])
                game = self.games[game_id]
                game['description'] = game['description'] or description
                game['descriptionSource'] = 'Companion summary of archived cabinet pilot'
                preview = archive.parent / 'previews' / f'optimized-{name}.png'
                if not game['art'] and preview.is_file():
                    self.assets[game_id] = preview, 'image/png'
                    game['art'] = f'/art/{game_id}'
                    game['artCredit'] = 'Archived arcade-control-assistant LCD guide preview'
                guide = archive.parent / 'previews' / f'{name}-moves-b154.png'
                if guide.is_file():
                    self.assets['moves/' + game_id] = guide, 'image/png'
                    self.guides[game_id] = f'/art/moves/{game_id}'
                self.history.append({'game': self.games[game_id], 'receipt': receipt, 'source': filename})
                self.controls.setdefault(game_id, []).extend(
                    {'core': 'fbneo', 'player': int(player), 'slot': str(item['slot']),
                     'action': item['label'], 'status': 'archived mapping', 'source': f'{receipt}. {scope}'}
                    for player, panel in proposals[name]['panels'].items() for item in panel)

    def identity(self, game_id, library_generation=None):
        """Return the private exact native identity; never expose ROM paths in web projections."""
        target = self.targets.get(game_id)
        if target is None:
            raise KeyError('Unknown catalog game ID')
        from shared_identity import from_catalog_target
        return from_catalog_target(game_id, target, library_generation)

    def identity_snapshot(self):
        """Return private GameIdentity v1 records in opaque ID order."""
        from shared_identity import from_catalog_target
        from shared.identity_bridge import IdentityBridge, target_generation

        entries = tuple(self.targets.items())
        targets = tuple(target for _, target in entries)
        generation = target_generation(targets)
        records = tuple(from_catalog_target(game_id, target, generation)
                        for game_id, target in entries)
        IdentityBridge(records, targets)
        return tuple(sorted(records, key=lambda record: record.game_id))

    def detail(self, game_id):
        return dict(self.games[game_id], controls=self.controls.get(game_id, []),
                    tips=self.tips.get(game_id, []), geometry=self.geometry,
                    guide=self.guides.get(game_id), manual=self.manuals.get(game_id), moves=self.moves.get(game_id, []))

    def browse(self, filters, candidates=None):
        query = filters.get('q', '').casefold().split()
        system, genre, players = (filters.get(k, '') for k in ('system', 'genre', 'players'))
        names = self.native['systemNames'] if self.native else SYSTEMS
        if self.native or self.saved_native:
            if self.native and filters.get('collection'):
                candidates = [self.games[i] for i in self.native['members'].get(filters['collection'], ())]
            elif filters.get('scope') == 'favorites':
                candidates = [g for g in self.ordered if g['cabinetFavorite'] is True]
            elif filters.get('scope') == 'history':
                candidates = [entry['game'] for entry in self.history]
        matches = [g for g in (self.ordered if candidates is None else candidates) if
                   (not system or g['system'] == system) and (not genre or (g.get('genreId') if self.native else g['genre']) == genre) and
                   (not players or (players == 'multi' and (g['players'] or 0) >= 2) or
                    (players == 'solo' and g['players'] == 1) or (players == 'unknown' and g['players'] is None)) and
                   all(word in ' '.join((g['title'], g['system'], names.get(g['system'], ''),
                                         g['genre'], g.get('exportGenreLabel', ''), g['publisher'])).casefold() for word in query)]
        sort = filters.get('sort')
        if sort in ('az', 'za'):
            matches.sort(key=lambda g: (g['title'].casefold(), g['id']), reverse=sort == 'za')
        columns = {'system': lambda g: (self.native['systemOrder'].index(g['system']) if self.native else
                                       names.get(g['system'], g['system']).casefold()),
                   'genre': lambda g: g['genre'].casefold() or '\uffff',
                   'year': lambda g: g['year'] or 9999}
        if sort in columns:
            matches.sort(key=columns[sort])
        if sort == 'rating':
            matches.sort(key=lambda g: -(g['rating'] or 0))
        if sort == 'players':
            matches.sort(key=lambda g: -(g['players'] or 0))
        pages = max(1, (len(matches) + 23) // 24)
        raw = filters.get('page', '')
        page = min(pages, max(1, int(raw))) if raw.isascii() and raw.isdigit() and len(raw) <= 6 else 1
        return {'games': matches[(page-1)*24:page*24], 'total': len(matches), 'page': page, 'pages': pages}

    def home(self):
        rated = sorted((g for g in self.ordered if g['rating']), key=lambda g: -g['rating'])
        result = {'history': self.history[:8] if self.native or self.saved_native else self.history, 'cabinetFavorites': [g for g in self.ordered if g['cabinetFavorite']][:8],
                'multiplayer': [g for g in (self.ordered if self.native else rated) if (g['players'] or 0) >= 2][:8],
                'rated': rated[:8], 'systems': dict(Counter(g['system'] for g in self.ordered)),
                'genres': dict(Counter(g['genre'] for g in self.ordered if g['genre'])),
                'systemNames': SYSTEMS, 'total': len(self.ordered)}
        if self.native:
            systems = Counter(g['system'] for g in self.ordered)
            genres = Counter(g['genreId'] for g in self.ordered)
            result.update({k: v for k, v in self.native.items() if k != 'members'})
            result['systems'] = {key: systems[key] for key in self.native['systemOrder']}
            result['genres'] = {genre['id']: genres[genre['id']] for genre in self.native['genreDefinitions']}
        if self.saved_native:
            result['savedNative'] = self.saved_native
        return result

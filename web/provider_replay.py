"""Bounded readers for explicitly pinned, local provider evidence."""
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

SHA256 = re.compile(r'[a-f0-9]{64}')


@contextmanager
def local_file(path):
    # The operator selects the containing directory. Never follow a payload symlink
    # or wait on a pipe supplied in place of a regular file.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Provider evidence must be a regular file')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def pin_stream(stream, pin, limit):
    if not isinstance(pin, str) or not SHA256.fullmatch(pin):
        raise ValueError('Invalid provider evidence SHA-256')
    if os.fstat(stream.fileno()).st_size > limit:
        raise ValueError('Provider evidence exceeds size limit')
    digest = hashlib.sha256()
    remaining = limit
    while chunk := stream.read(min(65536, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            raise ValueError('Provider evidence exceeds size limit')
        digest.update(chunk)
    if digest.hexdigest() != pin:
        raise ValueError('Provider evidence failed integrity check')
    stream.seek(0)


def pinned_bytes(path, pin, limit):
    if not isinstance(pin, str) or not SHA256.fullmatch(pin):
        raise ValueError('Invalid provider evidence SHA-256')
    if type(limit) is not int or limit <= 0:
        raise ValueError('Invalid provider evidence size limit')
    with local_file(path) as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit or hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError('Provider evidence failed size or integrity check')
    return raw


def pinned_json(path, pin, limit):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('Duplicate provider JSON key')
        return result

    def invalid_constant(value):
        raise ValueError('Invalid provider JSON constant')

    raw = pinned_bytes(path, pin, limit)
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique, parse_constant=invalid_constant)
    except RecursionError as error:
        raise ValueError('Provider JSON nesting exceeds limit') from error


def safe_parts(name):
    if (not isinstance(name, str) or not 0 < len(name) <= 512 or
            any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
                or char in '\\:' for char in name)):
        raise ValueError('Unsafe provider member name')
    parts = name.split('/')
    if any(part in ('', '.', '..') or part != part.strip() for part in parts):
        raise ValueError('Unsafe provider member name')
    return parts


def sibling(manifest, name, suffix):
    if len(safe_parts(name)) != 1 or PurePosixPath(name).suffix != suffix:
        raise ValueError('Provider evidence requires a sibling ' + suffix + ' file')
    return manifest.parent / name


GUIDE_INDEX_LIMIT = 2 * 1024 * 1024
GUIDE_KINDS = frozenset(('gameplay', 'moves', 'tips', 'walkthrough', 'manual'))
GUIDE_ROUTES = {
    'StrategyWiki': ('strategywiki.org', r'/wiki/[A-Za-z0-9_.()!,%-]+(?:/[A-Za-z0-9_.()!,%-]+)*'),
    'GameFAQs': ('gamefaqs.gamespot.com', r'/(?:arcade|dreamcast|gameboy|genesis|nes)/[0-9]+-[a-z0-9-]+/faqs/[0-9]+'),
    'MKWarehouse': ('www.mortalkombatwarehouse.com', r'/mk3/(?:kombatkodes|[a-z0-9]+/moves)/'),
    'Gaming History': ('www.arcade-history.com', r'/game/[0-9]+/[a-z0-9-]+'),
    'Shmups Wiki': ('shmups.wiki', r'/library/[A-Za-z0-9_]+'),
    'MKKomplete': ('icemantraveler.github.io', r'/mkksg/non_mk/streetfighter/sf2/1991_sf2tww\.htm'),
}


def guide_url(provider, url, system):
    if (provider not in GUIDE_ROUTES or not isinstance(url, str)
            or not 1 <= len(url) <= 512 or not url.isascii()
            or any(ord(char) <= 32 or ord(char) == 127 or char in '\\?#' for char in url)
            or re.search(r'%(?![0-9a-fA-F]{2})', url)):
        raise ValueError('Invalid guide URL')
    host, route = GUIDE_ROUTES[provider]
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc != host or not url.startswith('https://')
            or not re.fullmatch(route, parsed.path)):
        raise ValueError('Guide URL outside reviewed provider routes')
    path = unquote(parsed.path, errors='strict')
    if any(part in ('.', '..') for part in path.split('/')) or re.search(r'[^/A-Za-z0-9_.()!,-]', path):
        raise ValueError('Unsafe encoded guide path')
    if path.count('/') != parsed.path.count('/'):
        raise ValueError('Encoded separator in guide URL')
    if provider == 'GameFAQs':
        expected = {'fbneo': 'arcade', 'mame': 'arcade', 'gb': 'gameboy', 'megadrive': 'genesis'}.get(system, system)
        if path.split('/')[1] != expected:
            raise ValueError('Guide platform differs from native system')
    if provider in ('MKWarehouse', 'Gaming History', 'MKKomplete') and system not in ('fbneo', 'mame'):
        raise ValueError('Arcade guide requires an arcade system')
    return url


def native_guide_urls(detail):
    urls = set()
    for key in ('guide', 'manual'):
        existing = detail.get(key)
        if isinstance(existing, (list, tuple)) and len(existing) == 2 and isinstance(existing[1], str):
            urls.add(unquote(existing[1]))
    return urls


class GuideIndex:
    """Reviewed links bound to literal native system and ROM filename stem."""

    fields = ('title', 'url', 'provider', 'kind', 'language', 'status')
    states = frozenset(('verified', 'candidate', 'ambiguous', 'broken', 'deferred'))

    def __init__(self, data):
        self.rows = {}
        if (not isinstance(data, dict) or set(data) != {'schema', 'guides'} or type(data['schema']) is not int
                or data['schema'] != 1 or not isinstance(data['guides'], list) or len(data['guides']) > 56000):
            raise ValueError('Invalid guide index schema')
        required = {*self.fields, 'system', 'rom', 'reviewed', 'evidence'}
        for row in data['guides']:
            if (not isinstance(row, dict) or set(row) != required
                    or any(not isinstance(value, str) or not value or value.strip() != value
                           or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
                           for value in row.values())
                    or not re.fullmatch(r'[a-z0-9_-]{1,32}', row['system'])
                    or len(row['rom']) > 255 or row['rom'] in ('.', '..') or re.search(r'[/\\]', row['rom'])
                    or len(row['title']) > 120 or len(row['evidence']) > 400
                    or row['status'] not in self.states or row['kind'] not in GUIDE_KINDS
                    or not re.fullmatch(r'[a-z]{2,3}(?:-[a-z]{2})?', row['language'])
                    or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', row['reviewed'])):
                raise ValueError('Invalid guide record')
            reviewed = date.fromisoformat(row['reviewed'])
            guide_url(row['provider'], row['url'], row['system'])
            entries = self.rows.setdefault((row['system'], row['rom']), {})
            # Keep percent-encoded spelling variants from duplicating links.
            key = unquote(row['url'])
            if key in entries or len(entries) >= 12:
                raise ValueError('Duplicate or excessive guide links for a game')
            entries[key] = (reviewed, dict(row))

    @classmethod
    def load(cls, path, pin):
        return cls(pinned_json(path, pin, GUIDE_INDEX_LIMIT))

    def records(self, target):
        if target is None:
            return ()
        system, path = target
        return self.rows.get((system, PurePosixPath(path).stem), {}).values()

    def links(self, target, detail, *, today=None):
        today = today or date.today()
        native_urls = native_guide_urls(detail)
        links = [row for reviewed, row in self.records(target)
                 if timedelta(0) <= today - reviewed <= timedelta(days=90) and row['status'] == 'verified'
                 and unquote(row['url']) not in native_urls
                 and (row['kind'] != 'manual' or not (detail.get('nativeManual') or detail.get('localManual')))]
        # Stable ordering preserves the independently reviewed source order for ties.
        links.sort(key=lambda row: (row['kind'] == 'manual', row['language'] != 'en'))
        return [{field: row[field] for field in self.fields} for row in links]


# Reviewed pilot evidence shipped with the signed web runtime.
GUIDE_SEED = {'guides': [{'evidence': 'Indexed page includes a distinct NES input column. Direct page read unavailable.',
             'kind': 'gameplay',
             'language': 'en',
             'provider': 'StrategyWiki',
             'reviewed': '2026-12-06',
             'rom': 'Super Mario Bros. (World)',
             'status': 'candidate',
             'system': 'nes',
             'title': 'NES gameplay',
             'url': 'https://strategywiki.org/wiki/Super_Mario_Bros./Gameplay'},
            {'evidence': 'Direct page review. The 1991 World Warrior arcade move list covers the original '
                         'selectable fighters.',
             'kind': 'moves',
             'language': 'en',
             'provider': 'MKKomplete',
             'reviewed': '2026-12-06',
             'rom': 'sf2',
             'status': 'verified',
             'system': 'fbneo',
             'title': 'World Warrior move list',
             'url': 'https://icemantraveler.github.io/mkksg/non_mk/streetfighter/sf2/1991_sf2tww.htm'},
            {'evidence': 'Indexed full walkthrough describes the Genesis original. Direct page read '
                         'unavailable.',
             'kind': 'walkthrough',
             'language': 'en',
             'provider': 'StrategyWiki',
             'reviewed': '2026-12-06',
             'rom': 'Sonic the Hedgehog (USA, Europe)',
             'status': 'candidate',
             'system': 'megadrive',
             'title': 'Green Hill walkthrough',
             'url': 'https://strategywiki.org/wiki/Sonic_the_Hedgehog/Green_Hill'},
            {'evidence': 'Indexed Game Boy article covers game modes and link play. Direct page read '
                         'unavailable.',
             'kind': 'gameplay',
             'language': 'en',
             'provider': 'StrategyWiki',
             'reviewed': '2026-12-06',
             'rom': 'Tetris (World) (Rev A)',
             'status': 'candidate',
             'system': 'gb',
             'title': 'Game Boy Tetris guide',
             'url': 'https://strategywiki.org/wiki/Tetris_%28Game_Boy%29'},
            {'evidence': 'Direct review of arcade MK3 versus and unlock codes. Gaming History corroborates '
                         'revision 2.1 applicability.',
             'kind': 'tips',
             'language': 'en',
             'provider': 'MKWarehouse',
             'reviewed': '2026-12-06',
             'rom': 'mk3',
             'status': 'verified',
             'system': 'fbneo',
             'title': 'Arcade Kombat Kodes',
             'url': 'https://www.mortalkombatwarehouse.com/mk3/kombatkodes/'},
            {'evidence': 'Direct page review of polarity and scoring with an explicit Japanese Dreamcast '
                         'port comparison.',
             'kind': 'gameplay',
             'language': 'en',
             'provider': 'Shmups Wiki',
             'reviewed': '2026-12-06',
             'rom': 'Ikaruga (Japan)',
             'status': 'verified',
             'system': 'dreamcast',
             'title': 'Polarity, scoring and port differences',
             'url': 'https://shmups.wiki/library/Ikaruga'},
            {'evidence': 'Indexed Dreamcast walkthrough covers bosses and routes. Direct page read '
                         'unavailable.',
             'kind': 'walkthrough',
             'language': 'en',
             'provider': 'GameFAQs',
             'reviewed': '2026-12-06',
             'rom': 'Gauntlet Legends (USA)',
             'status': 'candidate',
             'system': 'dreamcast',
             'title': 'Dreamcast walkthrough',
             'url': 'https://gamefaqs.gamespot.com/dreamcast/197430-gauntlet-legends/faqs/24469'},
            {'evidence': 'Indexed Dreamcast guide covers mission play and attacks. Direct page read '
                         'unavailable.',
             'kind': 'walkthrough',
             'language': 'en',
             'provider': 'GameFAQs',
             'reviewed': '2026-12-06',
             'rom': 'Dynamite Cop! (USA)',
             'status': 'candidate',
             'system': 'dreamcast',
             'title': 'Dreamcast mission walkthrough',
             'url': 'https://gamefaqs.gamespot.com/dreamcast/197191-dynamite-cop/faqs/6965'},
            {'evidence': 'Indexed gameplay page identifies Game Boy multiplayer. Direct page read '
                         'unavailable.',
             'kind': 'gameplay',
             'language': 'en',
             'provider': 'StrategyWiki',
             'reviewed': '2026-12-06',
             'rom': 'Faceball 2000 (USA)',
             'status': 'candidate',
             'system': 'gb',
             'title': 'Faceball 2000 gameplay',
             'url': 'https://strategywiki.org/wiki/Faceball_2000/Gameplay'},
            {'evidence': 'Direct page review covers shared sword, scoring and field mechanics and identifies '
                         'the Dreamcast port.',
             'kind': 'gameplay',
             'language': 'en',
             'provider': 'Shmups Wiki',
             'reviewed': '2026-12-06',
             'rom': 'Chaos Field (Japan)',
             'status': 'verified',
             'system': 'dreamcast',
             'title': 'Field switching and ship mechanics',
             'url': 'https://shmups.wiki/library/Chaos_Field'}],
 'schema': 1}

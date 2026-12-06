"""Read saved Recalbox catalog metadata and exact native document references.

Recalbox remains the catalog and media authority. This adapter does not scrape,
write gamelists, or read document contents; it only resolves existing references.
"""
from collections import OrderedDict
from dataclasses import dataclass
import os
from functools import lru_cache
from itertools import islice
from pathlib import Path, PurePosixPath
from threading import RLock
import xml.etree.ElementTree as ET

_CATALOG_CACHE = OrderedDict()
_CATALOG_CACHE_LOCK = RLock()
_CATALOG_CACHE_LIMIT = 8
_MAX_CATALOG_BYTES = 16 * 1024 * 1024

_AMBIGUOUS = object()

def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

def _catalog_path(value, configured_system_dir, system_dir):
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = system_dir / candidate
    candidate = candidate.absolute()
    for allowed_root in (configured_system_dir, system_dir):
        try:
            relative = candidate.relative_to(allowed_root.absolute())
            return system_dir.joinpath(*relative.parts)
        except ValueError:
            continue
    return candidate

def _load_catalog(catalog, configured_system_dir, system_dir):
    """Cache an exact-path index until catalog identity/mtime changes."""
    stat = catalog.lstat()
    signature = _stamp(stat)
    key = (str(catalog), str(configured_system_dir.absolute()), str(system_dir))
    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(key)
        if cached and cached[0] == signature:
            _CATALOG_CACHE.move_to_end(key)
            return cached[1]
    index = None
    if stat.st_size <= _MAX_CATALOG_BYTES:
        with os.fdopen(os.open(catalog, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            opened = os.fstat(stream.fileno())
            opened_signature = _stamp(opened)
            if opened_signature == signature and opened.st_size <= _MAX_CATALOG_BYTES:
                raw = stream.read(_MAX_CATALOG_BYTES + 1)
                after = os.fstat(stream.fileno())
                if (len(raw) == opened.st_size and _stamp(after) == opened_signature
                        and b'\0' not in raw):
                    text_xml = raw.decode('utf-8-sig')
                    if '<!DOCTYPE' not in text_xml.upper() and '<!ENTITY' not in text_xml.upper():
                        game_list = ET.fromstring(text_xml)
                        if game_list.tag == 'gameList':
                            index = {}
                            for game in game_list.findall('game'):
                                paths = game.findall('path')
                                candidates = [
                                    _catalog_path(path.text or '', configured_system_dir, system_dir)
                                    for path in paths if (path.text or '').strip()
                                ]
                                if len(paths) != 1 or len(candidates) != 1 or any(len(path) for path in paths):
                                    for candidate in candidates:
                                        index[candidate] = _AMBIGUOUS
                                    continue
                                candidate = candidates[0]
                                if candidate in index:
                                    index[candidate] = _AMBIGUOUS
                                else:
                                    index[candidate] = game
    if _stamp(catalog.lstat()) != signature:
        return None
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE[key] = (signature, index)
        _CATALOG_CACHE.move_to_end(key)
        while len(_CATALOG_CACHE) > _CATALOG_CACHE_LIMIT:
            _CATALOG_CACHE.popitem(last=False)
    return index


_FIELDS = {
    'manual': ('manual', frozenset({'.pdf'})),
    'map': ('maps', frozenset({'.bmp', '.gif', '.jpg', '.jpeg', '.png', '.webp'})),
    # Recalbox documents Tips as text but does not document a file suffix.
    'tips': ('tips', frozenset()),
}

@dataclass(frozen=True)
class NativeDocument:
    kind: str
    path: Path


@dataclass(frozen=True)
class NativeDocumentLookup:
    known: bool
    documents: tuple = ()
    referenced_kinds: frozenset = frozenset()
    coverage_complete: bool = False


def _lookup_game(rom_path, rom_root):
    try:
        raw_rom = Path(rom_path)
        if '..' in raw_rom.parts:
            return None
        if rom_root is None:
            roots = ('/recalbox/share/roms', '/recalbox/share_init/roms')
            rom_root = next((root for root in roots
                             if str(raw_rom).startswith(root + '/')), roots[0])
        configured_root = Path(rom_root).absolute()
        rom = raw_rom.absolute()
        try:
            relative_rom = rom.relative_to(configured_root)
        except ValueError:
            return None
        root = configured_root.resolve(strict=True)
        rom = root.joinpath(*relative_rom.parts)
        if rom == root or root not in rom.parents:
            return None
        if not relative_rom.parts:
            return None
        system_dir = root / relative_rom.parts[0]
        if (system_dir.parent != root or system_dir.is_symlink()
                or not system_dir.is_dir()
                or not system_dir.resolve(strict=True).is_relative_to(root.resolve(strict=True))):
            return None
        current = system_dir
        for part in relative_rom.parts[1:]:
            current = current / part
            if current.is_symlink():
                return None
        catalog = system_dir / 'gamelist.xml'
        if catalog.is_symlink() or not catalog.is_file():
            return None
        configured_system_dir = configured_root / relative_rom.parts[0]
        index = _load_catalog(catalog, configured_system_dir, system_dir)
        if index is None:
            return None
        game = index.get(rom)
        if game is None or game is _AMBIGUOUS:
            return None
        return game, system_dir, configured_root / relative_rom.parts[0]
    except (OSError, UnicodeError, ValueError, ET.ParseError, RuntimeError):
        return None


def clip_metadata(rom_path, *, rom_root=None):
    """Read existing native metadata for the exact screensaver ROM."""
    match = _lookup_game(rom_path, rom_root)
    if match is None:
        return {}
    game, system_dir, _ = match
    fields = {}
    for key in ('name', 'releasedate', 'publisher', 'genre', 'players', 'marquee', 'image', 'thumbnail'):
        entries = game.findall(key)
        if len(entries) == 1 and not len(entries[0]):
            value = entries[0].text or ''
            if value.strip():
                fields[key] = str(system_dir / value) if key in ('marquee', 'image', 'thumbnail') else value.strip()
    return fields


@lru_cache(maxsize=256)
def _saved_favorites(catalog, configured_dir, system_dir, stamp):
    index = _load_catalog(catalog, configured_dir, system_dir)
    if index is None or _stamp(catalog.lstat()) != stamp:
        return None
    favorites = []
    for rom, game in index.items():
        if game is _AMBIGUOUS or '..' in rom.parts or not rom.is_relative_to(system_dir):
            return None
        flags = game.findall('favorite')
        if not flags:
            continue
        if len(flags) != 1 or len(flags[0]):
            return None
        flag = (flags[0].text or '').strip().lower()
        if flag not in ('1', '0', 'true', 'false'):
            return None
        if flag not in ('1', 'true'):
            continue
        media = []
        for key in ('image', 'thumbnail', 'marquee'):
            entries = game.findall(key)
            if len(entries) == 1 and not len(entries[0]) and (entries[0].text or '').strip():
                media.append(str(system_dir / entries[0].text.strip()))
        favorites.append((str(rom), tuple(media)))
    return tuple(favorites)


def saved_favorites(rom_roots):
    """Refresh saved native favorite flags independently of the LCD index."""
    catalogs = []
    favorites = {}
    total_bytes = 0
    try:
        for configured in map(Path, rom_roots):
            try:
                root = configured.resolve(strict=True)
            except FileNotFoundError:
                continue
            children = sorted(islice(root.iterdir(), 257))
            if len(children) > 256:
                return None
            for system_dir in children:
                if not system_dir.is_dir():
                    continue
                if system_dir.is_symlink():
                    return None
                catalog = system_dir / 'gamelist.xml'
                if (system_dir / 'gamelist.zip').exists():
                    return None
                try:
                    stamp = _stamp(catalog.lstat())
                except FileNotFoundError:
                    continue
                total_bytes += stamp[2]
                if total_bytes > 64 * 1024 * 1024 or len(catalogs) >= 256:
                    return None
                members = _saved_favorites(catalog, configured / system_dir.name, system_dir, stamp)
                if members is None:
                    return None
                catalogs.append((catalog, stamp))
                for rom, media in members:
                    path = Path(rom)
                    if not path.resolve().is_relative_to(system_dir) or not path.is_file():
                        return None
                    favorites[rom] = media
        if catalogs and all(_stamp(path.lstat()) == stamp for path, stamp in catalogs):
            return tuple(sorted(favorites.items()))
    except (OSError, ValueError, RuntimeError, ET.ParseError):
        pass
    return None


def lookup_documents_for_game(rom_path, *, rom_root=None):
    """Return existing native document refs for an exact absolute ROM path.

    Any malformed/oversized catalog, duplicate field, identity mismatch,
    unsupported reference, symlink, or path escape fails closed with an empty
    tuple. UTF-8 XML is required. When no root is supplied, both Recalbox ROM
    roots are recognized; all system/media children are checked as non-symlinks.
    """
    match = _lookup_game(rom_path, rom_root)
    if match is None:
        return NativeDocumentLookup(False)
    game, system_dir, configured_system_dir = match
    try:
        found = []
        referenced_kinds = set()
        media_root = system_dir / 'media'
        for kind, (field, extensions) in _FIELDS.items():
            values = game.findall(field)
            if not values:
                continue
            if len(values) != 1 or len(values[0]):
                continue
            raw_ref = values[0].text or ''
            if not raw_ref.strip():
                continue
            referenced_kinds.add(kind)
            ref_path = Path(raw_ref)
            if ref_path.is_absolute():
                if '..' in ref_path.parts:
                    continue
                absolute_ref = ref_path.absolute()
                alias_system_dir = configured_system_dir
                relative_ref = None
                for allowed_root in (system_dir, alias_system_dir):
                    try:
                        relative_ref = absolute_ref.relative_to(allowed_root.absolute())
                        break
                    except ValueError:
                        pass
                if relative_ref is None:
                    continue
                ref = PurePosixPath(*relative_ref.parts)
            else:
                ref = PurePosixPath(raw_ref.removeprefix('./'))
            if ('..' in ref.parts or not ref.parts or ref.parts[0] != 'media'):
                continue
            expected_dir = {'manual':'manuals', 'map':'maps', 'tips':'tipsandtricks'}[kind]
            if len(ref.parts) < 3 or ref.parts[1] != expected_dir:
                continue
            suffix = Path(ref.name).suffix.lower()
            if extensions and suffix not in extensions:
                continue
            asset = (system_dir / Path(*ref.parts)).absolute()
            if media_root not in asset.parents:
                continue
            current = system_dir
            unsafe = False
            for part in ref.parts:
                current = current / part
                if current.is_symlink():
                    unsafe = True
                    break
            if unsafe:
                continue
            if not asset.is_file():
                # A referenced but missing asset is not a complete inventory.
                continue
            found.append(NativeDocument(kind, asset))
        # A per-game XML record is not an independent freshness/completeness receipt.
        return NativeDocumentLookup(True, tuple(found), frozenset(referenced_kinds),
                                    coverage_complete=False)
    except (OSError, ET.ParseError, ValueError, LookupError, UnicodeError, RuntimeError):
        return NativeDocumentLookup(False)


def documents_for_game(rom_path, *, rom_root=None):
    """Return only currently resolvable files for a known game catalog row."""
    return lookup_documents_for_game(rom_path, rom_root=rom_root).documents

"""Scoped Recalbox-next asset discovery and read-only raster cache lookup."""
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

ES_SETTINGS = Path('/recalbox/share/system/.emulationstation/es_settings.cfg')
THEME_PARENTS = tuple(map(Path, (
    '/recalbox/share/system/.emulationstation/themes',
    '/recalbox/share/themes',
    '/recalbox/share_init/system/.emulationstation/themes',
    '/recalbox/share_init/themes',
    '/usr/share/emulationstation/themes',
    '/recalbox/system/resources/themes',
)))
SYSTEM_ID = re.compile(r'[a-zA-Z0-9_-]+')
ASSETS = Path('data/arts/systems_assets')
LOGOS = Path('data/arts/systems_logos')
REGIONS = ('eu', 'jp', 'us')
HARDWARE = ('consolegamecontroller', 'consolegame')
COLLECTION_ALIASES = {'favorite': 'favorites', 'all': 'allgames'}
VIRTUAL_ART = frozenset(('favorites', 'allgames', 'lastplayed'))
MARQUEE_SIZE = (700, 322)
SVG_LIMIT = 2 * 1024 * 1024
PNG_LIMIT = 1024 * 1024


def bounded_read(path, limit):
    if path.is_file():
        with path.open('rb') as stream:
            raw = stream.read(limit + 1)
        if len(raw) <= limit:
            return raw
    return b''


def safe_xml(raw):
    if not raw or b'\0' in raw or re.search(br'<!DOCTYPE|<!ENTITY', raw, re.I):
        raise ValueError('Unsupported XML')
    return ET.fromstring(raw.decode('utf-8-sig'))


def selected_theme(explicit=None, *, settings=None, parents=None):
    """Resolve the exact ES ThemeSet once at monitor start."""
    fields = {}
    try:
        raw = bounded_read(settings or ES_SETTINGS, 262144)
        # ES settings can be a flat sequence of typed settings.
        raw = re.sub(br'^\s*<\?xml\s[^?]*\?>', b'', raw.removeprefix(b'\xef\xbb\xbf'), count=1)
        config = safe_xml(b'<settings>' + raw + b'</settings>')
        nodes = config.findall('string') + config.findall('config/string')
        fields = {node.get('name'): node.get('value', '') for node in nodes}
    except (OSError, ValueError, ET.ParseError):
        pass
    region = fields.get('ThemeRegionName', '').lower()
    region = region if region in REGIONS else ''
    if explicit is not None:
        return explicit, region
    name = fields.get('ThemeSet', '')
    if SYSTEM_ID.fullmatch(name):
        for parent in THEME_PARENTS if parents is None else parents:
            root = parent / name
            try:
                if root.resolve().is_relative_to(parent.resolve()) and (root / 'theme.xml').is_file():
                    return root, region
            except (OSError, RuntimeError):
                continue
    return None, region


def theme_system_id(system):
    return COLLECTION_ALIASES.get(system, system)


def central_assets(system, region, branding_only, extensions):
    system = theme_system_id(system)
    if region not in REGIONS:
        region = ''
    variants = (f'{system}-{region}', system) if region else (system,)
    if not branding_only:
        for kind in HARDWARE:
            for variant in variants:
                for ext in extensions:
                    yield ASSETS / f'{variant}-{kind}{ext}'
    for variant in variants:
        for ext in extensions:
            yield LOGOS / f'{variant}{ext}'
    if system in VIRTUAL_ART:
        for ext in extensions:
            yield ASSETS / f'{system}-consolegame{ext}'


def local_file(root, relative):
    source = (root / relative).resolve(strict=True)
    if not source.is_relative_to(root.resolve()) or not source.is_file():
        raise ValueError('Asset is outside its root or is not a regular file')
    return source


def svg_bytes(path, limit=SVG_LIMIT):
    """Accept static SVG with fragment-only references and no external CSS."""
    return static_svg(bounded_read(path, limit))


def static_svg(raw):
    try:
        root = safe_xml(raw)
    except (ValueError, ET.ParseError):
        return b''
    if root.tag != '{http://www.w3.org/2000/svg}svg' or b'<?xml-stylesheet' in raw.lower():
        return b''
    for element in root.iter():
        tag = element.tag.rsplit('}', 1)[-1].lower()
        if tag in ('script', 'foreignobject'):
            return b''
        for name, value in element.attrib.items():
            name = name.rsplit('}', 1)[-1].lower()
            if name.startswith('on') or name == 'base':
                return b''
            if name in ('href', 'src') and not value.strip().startswith('#'):
                return b''
        values = list(element.attrib.values())
        if tag == 'style':
            values.extend(element.itertext())
        for value in values:
            if any(token in value for token in ('@', '\\', '/*')):
                return b''
            local_urls_removed = re.sub(r'''url\(\s*['"]?#[\w:.-]+['"]?\s*\)''', '', value, flags=re.I)
            if re.search(r'url\s*\(', local_urls_removed, re.I):
                return b''
    return raw


@lru_cache(maxsize=4)
def cache_manifest(path, signature):
    data = json.loads(bounded_read(path, 256 * 1024))
    if isinstance(data, dict) and data.get('version') == 1 and data.get('theme') == 'recalbox-next':
        entries = data.get('assets')
        if isinstance(entries, dict):
            return entries
    return {}


def cached_png(cache, root, relative):
    if cache is None:
        return None
    try:
        manifest = local_file(cache, 'manifest.json')
        info = manifest.stat()
        entry = cache_manifest(manifest, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)).get(relative.as_posix())
        if not isinstance(entry, dict):
            return None
        source = bounded_read(local_file(root, relative), SVG_LIMIT)
        source_hash = sha256(source).hexdigest()
        if not source or source_hash != entry.get('source_sha256'):
            return None
        raw = bounded_read(local_file(cache, f'{source_hash}.png'), PNG_LIMIT)
        if not raw or sha256(raw).hexdigest() != entry.get('png_sha256'):
            return None
        return BytesIO(raw)
    except (OSError, ValueError, RuntimeError):
        return None

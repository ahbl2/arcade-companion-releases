"""Local-only marquee views. Media fallback order inspired by Dynquee (MIT).
No network requests; assets must be under explicit trusted roots."""
from pathlib import Path
from io import BytesIO
from dataclasses import dataclass
from shutil import which
import subprocess
from PIL import Image,ImageDraw,ImageFont,ImageOps
import json,re
import xml.etree.ElementTree as ET
from native_documents import clip_metadata, saved_favorites
from native_theme import MARQUEE_SIZE, SYSTEM_ID, cached_png, central_assets, svg_bytes, theme_system_id, VIRTUAL_ART
from functools import lru_cache
@lru_cache(maxsize=32)
def font(size):
    for f in ('DejaVuSans.ttf','/usr/share/fonts/truetype/DejaVuSansCondensed.ttf'):
        try:return ImageFont.truetype(f,size)
        except OSError:pass
    return ImageFont.load_default(size=size)
def text(d,xy,value,size,width,fill='#edf5ff'):
    value=' '.join(str(value or '').split())
    f=font(size)
    original = value
    if f.getbbox(value)[2] > width or d.textlength(value,font=f)>width:
        while value and max(f.getbbox(value+'…')[2], d.textlength(value+'…',font=f)) > width:
            value=value[:-1]
        value+='…'
    observer = getattr(d, 'text_observer', None)
    if observer is not None:
        observer(xy, original, value, d.textbbox(xy, value, font=f),
                 d.textlength(value, font=f), width)
    d.text(xy,value,font=f,fill=fill)
RASTER = ('.png', '.jpg', '.jpeg', '.webp')
ROM_ROOTS = ('/recalbox/share/roms', '/recalbox/share_init/roms')


def safe_image(path,roots,size=(460,320), *, alpha=False):
    if not path:return None
    try:
        p=Path(path).resolve(strict=True)
        if not any(p.is_relative_to(Path(r).resolve()) for r in roots):return None
        if p.suffix.lower() not in RASTER or not p.is_file():return None
        if p.stat().st_size>20_000_000:return None
        with Image.open(p, formats=['PNG', 'JPEG', 'WEBP']) as im:
            if im.width*im.height>20_000_000:return None
            return ImageOps.contain(im.convert('RGBA' if alpha else 'RGB'),size,Image.Resampling.LANCZOS)
    except (OSError,ValueError,RuntimeError,Image.DecompressionBombError):return None
def select_art(root,system,path='',scraped='',box='',roots=()):
    root=Path(root)
    candidates=[]
    if SYSTEM_ID.fullmatch(system or ''):
        if path:
            stem=Path(path).stem
            candidates.extend(root/'games'/system/(stem+ext) for ext in ('.png','.jpg','.webp'))
        candidates.extend([scraped,box])
        candidates.extend(root/'systems'/(system+ext) for ext in ('.png','.jpg','.webp'))
    candidates.append(root/'default.png')
    for p in candidates:
        image=safe_image(p,(root,*roots))
        if image is not None:return image
    return None
@lru_cache(maxsize=8)
def svg_preview(converter, path, mtime_ns, size_bytes):
    """Render a small installed theme SVG from stdin, with no document base URI."""
    try:
        raw = svg_bytes(path, 262144)
        if not raw:
            return None
        result = subprocess.run(
            [converter, '--keep-aspect-ratio', '--width', '700', '--height', '322'],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=.5, check=True)
        with Image.open(BytesIO(result.stdout), formats=['PNG']) as image:
            if image.width <= MARQUEE_SIZE[0] and image.height <= MARQUEE_SIZE[1]:
                return image.convert('RGBA')
    except (OSError, ValueError, subprocess.SubprocessError, Image.DecompressionBombError):
        pass
    return None


def theme_image(path, root):
    if path and Path(path).suffix.lower() == '.svg':
        try:
            source = Path(path).resolve(strict=True)
            if not source.is_relative_to(root.resolve()) or not source.is_file():
                return None
            info = source.stat()
            converter = which('rsvg-convert')
            if converter and info.st_size <= 262144:
                return svg_preview(converter, source, info.st_mtime_ns, info.st_size)
        except (OSError, ValueError, RuntimeError):
            pass
        return None
    return safe_image(path, (root,), MARQUEE_SIZE, alpha=True)


def theme_art(theme_root, system, event_art, *, region='', cache=None, branding_only=False):
    """Read static artwork from the selected installed theme."""
    if theme_root is None or not SYSTEM_ID.fullmatch(system):
        return None
    theme_root = Path(theme_root)
    system = theme_system_id(system)
    if theme_root.name == 'recalbox-next':
        for relative in central_assets(system, region, branding_only, (*RASTER, '.svg')):
            png = cached_png(cache, theme_root, relative) if relative.suffix == '.svg' else None
            if png is not None:
                try:
                    with Image.open(png, formats=['PNG']) as image:
                        if image.width <= MARQUEE_SIZE[0] and image.height <= MARQUEE_SIZE[1]:
                            return image.convert('RGBA')
                except (OSError, ValueError, Image.DecompressionBombError):
                    pass
            art = theme_image(theme_root / relative, theme_root)
            if art is not None:
                return art
        return None
    system_dir = theme_root / system
    candidates = [] if branding_only else [event_art]
    names = ('logo', 'systemLogo') if branding_only else ('logo', 'systemLogo', 'systemArt', 'background')
    try:
        xml = (system_dir / 'theme.xml').resolve(strict=True)
        if xml.is_relative_to(theme_root.resolve()) and xml.is_file():
            with xml.open('rb') as stream:
                raw = stream.read(262145)
            if len(raw) <= 262144 and b'<!DOCTYPE' not in raw.upper() and b'<!ENTITY' not in raw.upper() and b'\0' not in raw:
                theme = ET.fromstring(raw.decode('utf-8-sig'))
                for name in names:
                    for view in theme.findall('view'):
                        if 'system' in re.split(r'[ ,]+', view.get('name', '')):
                            for image in view.findall('image'):
                                ref = (image.findtext('path') or '').strip()
                                if image.get('name') == name and ref:
                                    candidates.append(xml.parent / ref)
    except (OSError, UnicodeError, ValueError, RuntimeError, ET.ParseError):
        pass
    candidates.extend(folder / f'{name}{suffix}'
                      for name in (('logo',) if branding_only else ('logo', 'console', 'art', 'background'))
                      for folder in (system_dir / 'data', system_dir)
                      for suffix in ('.svg', *RASTER))
    for path in candidates:
        art = theme_image(path, theme_root)
        if art is not None:
            return art
    return None


@dataclass(frozen=True)
class BrowseQR:
    image: Image.Image
    position: str
    label: str

    @classmethod
    def load(cls, path):
        """Load a trusted, locally generated one-pixel-per-module asset."""
        with path.open(encoding='utf-8') as stream:
            config = json.loads(stream.read(16385))
        if not isinstance(config, dict):
            raise ValueError('invalid LCD QR configuration')
        visibility = config.get('visibility', 'always')
        if visibility == 'off':
            return None
        if visibility != 'always':
            raise ValueError('LCD QR visibility must be always or off; periodic idle admission is unavailable')
        size = config.get('size', 'small')
        position = config.get('position', 'auto')
        show_url = config.get('show_url', False)
        sizes = {'extra-small': 132, 'small': 176, 'medium': 215, 'large': 250}
        if size not in tuple(sizes) or position not in ('auto', 'top', 'bottom') or type(show_url) is not bool:
            raise ValueError('invalid LCD QR size, position or URL setting')
        url = config.get('url')
        rows = config.get('modules')
        if (not isinstance(url, str) or not re.fullmatch(r'https?://[^\s]+', url, re.ASCII)
                or not url.isascii() or not url.isprintable() or len(url) > 160
                or not isinstance(rows, list) or len(rows) not in range(21, 62, 4)
                or any(not isinstance(row, str) or len(row) != len(rows)
                       or not re.fullmatch('[01]+', row) for row in rows)):
            raise ValueError('invalid LCD QR asset')
        side = len(rows) + 8
        image = Image.new('L', (side, side), 255)
        image.paste(Image.frombytes('L', (len(rows), len(rows)),
                                    bytes(0 if bit == '1' else 255 for row in rows for bit in row)), (4, 4))
        side *= (sizes[size] + side // 2) // side
        return cls(image.resize((side, side), Image.Resampling.NEAREST).convert('RGB'),
                   position, url if show_url else '')

    def layout(self, mode):
        top = self.position == 'top' or (self.position == 'auto' and mode == 'system')
        width = max(self.image.width, int(font(self.label_size()).getlength(self.label) + 1))
        height = self.image.height + (32 if self.label else 0)
        x = 1880 - width
        y = 24 if top else 376 - height
        return x, y, width, height

    def label_size(self):
        # Fit long URLs without hiding any characters.
        return next(size for size in range(24, 0, -1)
                    if font(size).getlength(self.label) <= 440)

    def draw(self, frame, mode):
        x, y, width, _ = self.layout(mode)
        frame.paste(self.image, (x + (width - self.image.width) // 2, y))
        if self.label:
            ImageDraw.Draw(frame).text((x + width / 2, y + self.image.height + 3),
                                       self.label, font=font(self.label_size()),
                                       fill='#edf5ff', anchor='mt')


def qr_text_width(qr, mode, x, y, size, value, width):
    if qr is not None:
        left, top, _, height = qr.layout(mode)
        _, upper, _, lower = font(size).getbbox(' '.join(str(value or '').split()) + '…')
        if y + lower > top - 24 and y + upper < top + height + 24:
            return min(width, left - x - 24)
    return width


def marquee_layout(title, eyebrow, detail, footer, art, accent, *, qr=None, mode='system'):
    im = Image.new('RGB', (1920, 400), 'black')
    d = ImageDraw.Draw(im)
    x = 76
    if art is not None:
        d.rounded_rectangle((44, 32, 780, 368), radius=22, fill='#0b111b', outline='#314459', width=2)
        im.paste(art, (44+(736-art.width)//2, 32+(336-art.height)//2),
                 art if art.mode == 'RGBA' else None)
        x = 834
    width = 1850-x
    size = 86
    title_y = 119
    if (qr is not None and qr.label and mode == 'clip'
            and qr.layout(mode)[1] > title_y
            and d.textlength(title, font=font(size)) <= width
            and d.textlength(title, font=font(size)) > qr_text_width(qr, mode, x, title_y, size, title, width)):
        # Recover the space taken by the caption if the title clears the eyebrow.
        higher = title_y - 32
        if (higher + font(size).getbbox(title)[1] > 61 + font(31).getbbox(eyebrow)[3]
                and d.textlength(title, font=font(size)) <= qr_text_width(qr, mode, x, higher, size, title, width)):
            title_y = higher
    while size > 48 and d.textlength(title, font=font(size)) > qr_text_width(qr, mode, x, title_y, size, title, width):
        size -= 4
    for y, value, point_size, color in ((61, eyebrow, 31, accent), (title_y, title, size, '#edf5ff'),
                                        (237, detail, 37, '#d1deeb'), (307, footer, 30, '#9fb7cd')):
        text(d, (x, y), value, point_size, qr_text_width(qr, mode, x, y, point_size, value, width), color)
    if qr is not None:
        qr.draw(im, mode)
    return im


def favorite_collage(members):
    images = []
    for _, candidates in (members or ())[:20]:
        for candidate in candidates:
            image = safe_image(candidate, ROM_ROOTS, (300, 322), alpha=True)
            if image is not None:
                images.append(image)
                break
        if len(images) == 5:
            break
    if len(images) < 3:
        return None
    return images


def collection_layout(title, label, count, images, qr=None):
    frame = Image.new('RGB', (1920, 400), 'black')
    left = 650
    right = qr.layout('system')[0] - 20 if qr else 1880
    tile = (right - left) // len(images)
    for index, image in enumerate(images):
        art = ImageOps.contain(image, (tile - 12, 322), Image.Resampling.LANCZOS)
        frame.paste(art, (left + index * tile + (tile - art.width) // 2,
                          (400 - art.height) // 2), art)
    draw = ImageDraw.Draw(frame)
    text(draw, (76, 61), label, 31, 555, '#f4cb83')
    text(draw, (76, 119), title, 72, 555)
    text(draw, (76, 237), count, 37, 555, '#d1deeb')
    text(draw, (76, 307), 'Select to browse games', 30, 555, '#9fb7cd')
    if qr is not None:
        qr.draw(frame, 'system')
    return frame


def system_page(c, system, name, art_root, theme_root, native, category, region, cache,
                all_games_art, favorites, qr=None):
    theme_id = theme_system_id(system)
    favorite = theme_id == 'favorites'
    collection = (category or theme_id in VIRTUAL_ART
                  or system.startswith(('auto-', 'custom-', 'collection-')))
    count = ''
    art = None
    if favorite:
        title, label = name or 'Favorites', 'FAVORITE GAMES'
        if favorites is not None:
            count = f'{len(favorites):,} saved favorite' + ('s' if len(favorites) != 1 else '')
        images = favorite_collage(favorites)
        if images:
            return collection_layout(title, label, count, images, qr)
    elif collection:
        title, label = name or ('All Games' if theme_id == 'allgames' else system), 'COLLECTION'
        if theme_id == 'allgames' and art_root is not None:
            art = safe_image(all_games_art, (art_root,), (1218, 322), alpha=True)
            if art is not None:
                return collection_layout(title, label, count, [art], qr)
    else:
        title, label = name or system or 'Choose a system', 'SYSTEM SELECT'
        n = c.execute('select count(*) from game where active=1 and system=?', (system,)).fetchone()[0]
        if n:
            count = f'{n:,} indexed game' + ('s' if n != 1 else '')
    art = theme_art(theme_root, theme_id, native.system_art if native else '',
                    region=region, cache=cache, branding_only=favorite or collection)
    if art is None and not collection and art_root is not None and SYSTEM_ID.fullmatch(system):
        root = Path(art_root)
        for extension in RASTER:
            art = safe_image(root / 'systems' / (system + extension), (root,), MARQUEE_SIZE, alpha=True)
            if art is not None:
                break
    return marquee_layout(title, label, count, 'Select to browse games', art,
                          '#f4cb83' if favorite else '#94d8f2', qr=qr)


def metadata(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def clip_page(path, system_name, row, native, qr=None):
    fields = clip_metadata(path)
    indexed = metadata(row[3]) if row else {}
    title = ((native.title if native else '') or fields.get('name')
             or (row[0] if row else '') or Path(path).stem or 'Game preview')
    release = ((native.year if native else '') or fields.get('releasedate')
               or indexed.get('releasedate') or indexed.get('year') or '')
    year = re.fullmatch(r'([1-9][0-9]{3})(?:[0-9]{4}(?:T[0-9]{6})?|-\d{2}-\d{2})?', str(release).strip())
    publisher = (native.publisher if native else '') or fields.get('publisher') or indexed.get('publisher')
    genre = (native.genre if native else '') or fields.get('genre') or indexed.get('genre')
    players = (native.players if native else '') or fields.get('players') or (row[2] if row else '')
    if str(players).strip() in ('0', '?', 'Unknown'):
        players = ''
    candidates = (native.marquee if native else '', fields.get('marquee'),
                  native.image if native else '', fields.get('image'),
                  native.box if native else '', fields.get('thumbnail'))
    art = None
    for candidate in candidates:
        art = safe_image(candidate, ROM_ROOTS, MARQUEE_SIZE, alpha=True)
        if art is not None:
            break
    return marquee_layout(
        title, system_name or (row[1] if row else '') or 'GAME PREVIEW',
        '  •  '.join(str(value) for value in (year[1] if year else '', publisher, genre) if value),
        f'Players: {players}' if players else '', art, '#9adcf5', qr=qr, mode='clip')


FAVORITES_UNREAD = object()


def render_browse(c,mode,path='',system='',system_name='',art_root=None,scraped='',box='',category=False,
                  *, native=None, theme_root=None, theme_region='', theme_cache=None,
                  all_games_art=None, favorites=FAVORITES_UNREAD, qr=None, menu_history=False):
    if mode == 'system':
        if theme_system_id(system) == 'favorites' and favorites is FAVORITES_UNREAD:
            favorites = saved_favorites(ROM_ROOTS)
        return system_page(c, system, system_name, art_root, theme_root, native, category,
                           theme_region, theme_cache, all_games_art, favorites, qr)
    row=c.execute('select title,system,players,metadata from game where path=? and active=1',(path,)).fetchone() if path else None
    if mode == 'clip':
        return clip_page(path, system_name or system, row, native, qr)
    im=Image.new('RGB',(1920,400),'black');d=ImageDraw.Draw(im)
    if row and mode=='browse':
        title,system,players,raw=row
        m=metadata(raw)
        header='GAME SELECT';sub='  •  '.join(str(v) for v in (system_name or system,m.get('genre'),m.get('publisher')) if v)
        detail=f'Players: {players}' if players else 'Player count unavailable'
        if m.get('favorite') in (True,1,'1','true'):detail+='   •   Favorite'
        footer='Select to play  •  Game-specific controls appear when verified'
    elif mode=='browse' and path:
        title = native.title if native and native.path == path and native.title else 'Game not indexed'
        header='GAME SELECT';sub='Library refresh may be required';detail='No controls assumed';footer='Arcade Control Assistant'
    elif mode=='browse':
        title='Browse games';header='ULTIMATE ARCADE';sub='Choose a game on the cabinet';detail='';footer=''
    else:
        title='ULTIMATE ARCADE';header='WELCOME';sub='Classic games • Consoles • Arcade';detail='Choose a system to begin';footer='Ready to play'
    if mode == 'browse' and path and menu_history:
        header = 'LAST OBSERVED GAME'
        footer = 'Move the cabinet selection to confirm the current game'
    art=select_art(art_root,system,path,scraped,box,ROM_ROOTS) if art_root else None
    if art:
        im.paste(art,(48+(460-art.width)//2,40+(320-art.height)//2));x=550
    else:
        x=55
    width=1860-x
    if mode != 'browse':
        qr = None
    for y, value, size, color in ((32, header, 30, '#76c6e5'), (79, title, 72, '#edf5ff'),
                                  (181, sub, 35, '#c2d3e3'), (245, detail, 38, '#edf5ff'),
                                  (343, footer, 25, '#8fa9bc')):
        text(d, (x, y), value, size, qr_text_width(qr, mode, x, y, size, value, width), color)
    if qr is not None:
        qr.draw(im, mode)
    return im

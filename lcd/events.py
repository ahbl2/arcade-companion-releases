"""Recalbox ES state v2 adapter. Local file is authoritative, not titles."""
from dataclasses import dataclass
from pathlib import PurePosixPath

from native_theme import SYSTEM_ID, VIRTUAL_ART, theme_system_id

ROM_PREFIXES = ('/recalbox/share/roms/', '/recalbox/share_init/roms/')
MENU_ACTIONS = ('gamelistbrowsing', 'systembrowsing')
CLIP_EXIT_ACTIONS = ('endgameclip', 'stopgameclip')
@dataclass(frozen=True)
class Event:
    kind:str
    path:str=''
    core:str=''
    emulator:str=''
    system:str=''
    system_name:str=''
    image:str=''
    box:str=''
    title:str=''
    marquee:str=''
    year:str=''
    publisher:str=''
    genre:str=''
    players:str=''
    video:str=''
    system_art:str=''
def state_fields(text):
    data={}
    for line in text.splitlines():
        if '=' in line:
            k,v=line.split('=',1);data[k]=v
    return data

def parse(text):
    data = state_fields(text)
    if data.get('Version')!='2.0': return None
    action=data.get('Action')
    path=data.get('GamePath','')
    prefix = next((prefix for prefix in ROM_PREFIXES if path.startswith(prefix)), '')
    relative = path[len(prefix):]
    valid = bool(prefix and len(PurePosixPath(relative).parts) >= 2
                 and '..' not in PurePosixPath(path).parts and data.get('IsFolder') == '0')
    param = data.get('ActionData')
    matches_path = param in (None, '', path, relative)
    if action == 'startgameclip' and (not valid or not matches_path):
        return None
    if action == 'gamelistbrowsing':
        valid = valid and matches_path and data.get('State') in (None, '', 'selected')
    if action in ('rungame','endgame') and not valid: return None
    kind={'gamelistbrowsing':'browse','rungame':'launch','endgame':'exit','systembrowsing':'system','startgameclip':'clip','sleep':'idle','endgameclip':'clip_exit','stopgameclip':'clip_exit','wakeup':'wake'}.get(action)
    if not kind:return None
    # Wake/stop snapshots can still carry the screensaver ROM. Only the
    # game-list action identifies a menu selection.
    if kind in ('wake', 'clip_exit', 'idle', 'system'):
        valid = False
    system = data.get('SystemId', '')
    if kind == 'system' and not system and SYSTEM_ID.fullmatch(param or ''):
        if theme_system_id(param) in VIRTUAL_ART:
            system = param
    return Event(
        kind=kind, path=path if valid else '', core=data.get('Core',''),
        emulator=data.get('Emulator',''), system=system,
        system_name=data.get('System',''),
        image=data.get('ImagePath','') if valid else '',
        box=(data.get('BoxPath') or data.get('ThumbnailPath', '')) if valid else '',
        title=data.get('Game','') if valid else '',
        marquee=data.get('MarqueePath','') if valid else '',
        year=(data.get('ReleaseDate') or data.get('Year','')) if valid else '',
        publisher=data.get('Publisher','') if valid else '',
        genre=data.get('Genre','') if valid else '',
        players=data.get('Players','') if valid else '',
        video=data.get('VideoPath','') if valid else '',
        system_art=data.get('ImagePath','') if kind == 'system' else '')

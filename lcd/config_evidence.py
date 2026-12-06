"""Read only controller-related settings from explicit launch configuration layers.
Does not claim runtime remap or physical equivalence."""
import re,hashlib
from pathlib import Path
KEY=re.compile(r'input_(?:player[12]_[a-zA-Z0-9_]+|libretro_device_p[12]|remap_binds_enable|remapping_directory|remap_sort_by_controller_enable|driver|joypad_driver|autodetect_enable|enable_hotkey_btn|exit_emulator_btn)|auto_(?:overrides|remaps)_enable|rgui_config_directory')
LINE=re.compile(r'\s*([\w]+)\s*=\s*(?:"([^"]*)"|([^\s#]+))\s*(?:#.*)?')
def parse_settings(raw):
    values={}
    for line in raw.splitlines():
        if line.lstrip().startswith('#include'):raise ValueError('Unresolved config include')
        m=LINE.fullmatch(line)
        if m and KEY.fullmatch(m[1]):
            values[m[1]]=m[2] if m[2] is not None else m[3]
    return values
def inspect(launch,roots=('/recalbox/share/system/configs/retroarch','/tmp')):
    layers=[]
    for name in (launch.config,*launch.append):
        p=Path(name).resolve(strict=True)
        if not any(p.is_relative_to(Path(r).resolve()) for r in roots) or p.suffix!='.cfg' or p.stat().st_size>2000000:raise ValueError('Config outside allowed scope')
        raw=p.read_bytes()
        layers.append({'path':str(p),'sha256':hashlib.sha256(raw).hexdigest(),'settings':parse_settings(raw.decode('utf-8'))})
    return layers
def candidates(layers):
    result={}
    for layer in layers:
        for key,value in layer['settings'].items():result[key]=(value,layer['path'])
    return result

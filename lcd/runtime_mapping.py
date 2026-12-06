"""Fail-closed pilot mapping based on exact installed artifacts and launch settings."""
import json,sqlite3
from pathlib import Path
from layout_policy import Input
from runtime_evidence import find
from config_evidence import inspect,candidates
from verified_guidance import sha
from foundation import ROOT
ROM_ROOT=Path('/recalbox/share/roms')
CONFIG_ROOT=Path('/')
GAMES={str(ROM_ROOT/'fbneo'/f'{g}.zip'):g for g in ('mk3','umk3')}
REMAP=Path('/recalbox/share/system/.config/retroarch/config/remaps')
HASH='0c7ee769d8548b6840f306b3b55cdf1cc93acb903b1968d9d37db2ee81f0949a'
# Both exact pilot remaps were observed rewritten to this identical digest (B196/B197).
MK3_REWRITTEN='5e212308532b84046688c9afa966a42703d9a4d76b4e34049cb8ef1dbe7f28b4'
# Exact six-setting common remap observed during native B155 MK3 launch.
# Recalbox regenerates this file for the two connected controllers.
COMMON_B155='fd07c73ec8791fa65ae6f90a321554090d65c30a426acbf4156ca5c03f674440'
EVIDENCE_HASHES={
    'staged-remap-manifest-b82.json':'26fe2fd3f4dcde6563b3011f95a063e2f2cca21e6c2b7be2ea7ea765fe3c3385',
    'profile-remap-proposals-b69.json':'341189eb4c543532ffe56feeabacdf3ea17f3f04a9b5399279681854498594f2',
    'production-remap-b152.json':'c053ff777cdbd22d4118d902fab229d82e0fe32d8f7df83c0b187fb9c29a67e7',
    'controller-jamma-probes-b69.json':'4c6ac0a35d61274b2599b5851d92b4524b3bf84c6a5ddaa74eabdc42be9f710e',
}
def evidence(root,name):
    import hashlib
    raw=(root/'evidence'/name).read_bytes()
    if hashlib.sha256(raw).hexdigest()!=EVIDENCE_HASHES[name]:raise ValueError('evidence hash mismatch')
    return json.loads(raw)
def overrides_clear(remap,game):
    # RetroArch config overrides beside the core remap directory.
    directory=remap.parent/'FinalBurn Neo'
    return not any((directory/(n+'.cfg')).exists() for n in ('FinalBurn Neo','fbneo',game))

def rom_overrides_clear(path, rom_root=ROM_ROOT, config_root=CONFIG_ROOT):
    """Check configured ancestors through the ROM parent and the exact sidecar."""
    rom = Path(path)
    try:
        relative = rom.relative_to(rom_root)
        rom_root.relative_to(config_root)
        if not relative.parts or '..' in rom.parts:
            return False
        root = rom_root.resolve(strict=True)
        # Reject path aliases below the root and require the parent chain to exist.
        if rom.resolve(strict=True) != root / relative:
            return False
        suffix = '.retroarch.cfg'
        candidates = [rom.with_name(rom.name + suffix)]
        for directory in rom.parents:
            candidates.append(directory / suffix)
            if directory == config_root:
                break
        for candidate in candidates:
            try:
                candidate.lstat()
            except FileNotFoundError:
                continue
            return False
        return True
    except (OSError, ValueError, RuntimeError):
        return False

DEVICES=tuple(f'/dev/input/by-path/platform-fd500000.pcie-pci-0000:01:00.0-usb-0:1.{p}:1.0-event-joystick' for p in (3,4))
def device_order():
    return tuple(str(Path(p).resolve(strict=True)) for p in DEVICES)
def resolve(c,path,core,*,probe=find,config=inspect,fingerprint=sha,devices=device_order,root=ROOT,remap=REMAP,override_check=overrides_clear,rom_override_check=rom_overrides_clear):
    if core!='fbneo' or path not in GAMES:return None
    try:
        if not rom_override_check(path):return None
        game=GAMES[path]; launch=probe(path,core)
        if not launch or launch.rom!=path or launch.core!=core:return None
        manifest=next(m for m in evidence(root,'staged-remap-manifest-b82.json') if m['game']==game)
        proposal=evidence(root,'profile-remap-proposals-b69.json')[game]
        deployed=evidence(root,'production-remap-b152.json')
        capture=deployed['result']['capture']; relative=f'FinalBurn Neo/{game}.rmp'
        if not deployed['ok'] or not capture['ok'] or capture['after'][relative]!=HASH or manifest['remap_sha256']!=HASH:return None
        if any(proposal[k]!=manifest[k] for k in ('core_sha','rom_sha256')) or proposal['path']!=path:return None
        if not c.execute("select 1 from game where path=? and active=1 and system='fbneo'",(path,)).fetchone():return None
        if not c.execute("select 1 from descriptor_capture where path=? and core_sha=? and rom_sha=? and profile='diagnostic_default'",(path,manifest['core_sha'],manifest['rom_sha256'])).fetchone():return None
        profile=evidence(root,'controller-jamma-probes-b69.json')[game]['1541']
        if profile['core']['sha256']!=manifest['core_sha'] or profile['rom_sha256']!=manifest['rom_sha256'] or profile['profile']!='1541':return None
        if launch.config!='/recalbox/share/system/configs/retroarch/retroarchcustom.cfg' or launch.append!=(launch.config+'.overrides.cfg',):return None
        layers=config(launch); settings={k:v[0] for k,v in candidates(layers).items()}
        required={'input_driver':'udev','input_autodetect_enable':'false','auto_remaps_enable':'true','input_enable_hotkey_btn':'7','input_exit_emulator_btn':'6','rgui_config_directory':'~/.config/retroarch/config'}
        if any(settings.get(k)!=v for k,v in required.items()):return None
        if settings.get('auto_overrides_enable') not in ('true','false'):return None
        if settings['auto_overrides_enable']=='true' and not override_check(remap,game):return None
        if settings.get('input_joypad_driver')!='udev' or settings.get('input_remap_binds_enable')!='true' or settings.get('input_remap_sort_by_controller_enable')!='false':return None
        if settings.get('input_remapping_directory') not in ('~/.config/retroarch/config/remaps',str(remap)):return None
        if devices()!=('/dev/input/event0','/dev/input/event1'):return None
        panels=[]
        for p in (1,2):
            expected={f'input_player{p}_joypad_index':str(p-1),f'input_libretro_device_p{p}':'1'}
            expected.update({f'input_player{p}_{k}_btn':str(v) for v,k in enumerate(('b','y','x','l','a','r','start','select'))})
            expected.update({f'input_player{p}_{k}_axis':v for k,v in zip(('up','down','left','right'),('-1','+1','-0','+0'))})
            if any(settings.get(k)!=v for k,v in expected.items()):return None
            if any(k.startswith(f'input_player{p}_') and k.endswith(('_btn','_axis')) and k not in expected and v not in ('nul','-1') for k,v in settings.items()):return None
            rows=dict(c.execute('select slot,input_id from calibration where player=? and usb_path=? and verified=1',(p,DEVICES[p-1])))
            if rows!=dict(zip(('1','2','3','4','5','6','start','select'),map(str,(289,290,291,288,292,293,294,295)))):return None
            items=proposal['panels'][str(p)]
            if len(items)!=6 or {a['slot'] for a in items}!=set(range(1,7)):return None
            labels={}
            for descriptor in profile['descriptors']:
                if descriptor['port']==p-1 and descriptor['device']==1 and descriptor['index']==0:
                    labels.setdefault(descriptor['id'],set()).add(descriptor['description'])
            if any(labels.get(a['target'])!={a['label']} for a in items):return None
            if any(labels.get(i)!={label} for i,label in enumerate(('Coin','Start','Up','Down','Left','Right'),2)):return None
            panel={str(a['slot']):Input(a['label'],'verified') for a in items}
            panel.update(start=Input('Start','verified'),select=Input('Coin / Hotkey','verified'),joystick=Input('Move','verified'))
            panels.append(panel)
        if fingerprint(path)!=manifest['rom_sha256'] or fingerprint('/usr/lib/libretro/fbneo_libretro.so')!=manifest['core_sha'] or fingerprint(remap/relative) not in {HASH,MK3_REWRITTEN}:return None
        if fingerprint(remap/'common/common.rmp') not in (manifest['common_sha256'],COMMON_B155):return None
        if probe(path,core)!=launch or config(launch)!=layers or devices()!=('/dev/input/event0','/dev/input/event1'):return None
        if not rom_override_check(path):return None
        return panels[0],panels[1],('MK3: gameplay buttons operator-confirmed' if game=='mk3' else 'UMK3: six actions operator-confirmed; panel unspecified')
    except (OSError,ValueError,KeyError,TypeError,StopIteration,sqlite3.Error):return None

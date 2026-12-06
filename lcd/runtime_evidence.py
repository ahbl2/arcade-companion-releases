"""Read-only exact RetroArch process identity, based on installed Recalbox generator.
No process control, no config writes. Unknown/ambiguous evidence fails closed."""
from pathlib import Path
from dataclasses import dataclass
@dataclass(frozen=True)
class Launch:
    pid:int
    core:str
    rom:str
    config:str
    append:tuple
def identify(pid,argv,rom,core):
    if not argv or argv[0]!='/usr/bin/retroarch' or not core or not rom:return None
    if not rom.startswith(('/recalbox/share/roms/','/recalbox/share_init/roms/')) or '..' in Path(rom).parts:return None
    if not core.replace('_','').replace('-','').isalnum():return None
    args = argv[1:-1]
    if argv[-1] != rom or any(
        arg in ('--', '-c', '--libretro')
        or arg.startswith(('--config=', '--appendconfig=', '--libretro='))
        or (arg.startswith(('-c', '-L')) and arg not in ('-c', '-L'))
        for arg in args
    ):
        return None

    def setting(flag, *, optional=False):
        count = args.count(flag)
        if optional and count == 0:
            return ()
        if count != 1:
            raise ValueError('Ambiguous launch option')
        index = args.index(flag) + 1
        paths = args[index].split('|') if optional and index < len(args) else args[index:index+1]
        if not paths or any(not path.startswith('/') or '..' in Path(path).parts for path in paths):
            raise ValueError('Invalid launch option path')
        return tuple(paths)

    try:
        (library,) = setting('-L')
        (config,) = setting('--config')
        append = setting('--appendconfig', optional=True)
    except ValueError:
        return None
    if library != '/usr/lib/libretro/' + core + '_libretro.so':
        return None
    return Launch(pid, core, rom, config, append)
def find(rom,core,root='/proc'):
    matches=[]
    for p in Path(root).iterdir():
        if not p.name.isdecimal():continue
        try:
            if (p/'comm').read_text().strip()!='retroarch':continue
            raw=(p/'cmdline').read_bytes()
            argv=raw.rstrip(b'\0').decode().split('\0')
            match=identify(int(p.name),argv,rom,core)
            if match:matches.append(match)
        except (OSError,UnicodeError):continue
    return matches[0] if len(matches)==1 else None


def start_ticks(proc):
    prefix, separator, remaining = (proc / 'stat').read_text().rpartition(') ')
    fields = remaining.split()
    if (not separator or not prefix.startswith(f'{proc.name} (') or len(fields) <= 19
            or fields[0] in ('Z', 'X') or not fields[19].isdecimal() or int(fields[19]) <= 0):
        raise ValueError('Unreadable or inactive process identity')
    return int(fields[19])


def process_generation(rom, core, root='/proc'):
    """Identify the exact native process on demand for a guide request."""
    try:
        launch = find(rom, core, root)
        if launch is None:
            return None
        proc = Path(root) / str(launch.pid)
        ticks = start_ticks(proc)
        argv = (proc / 'cmdline').read_bytes().rstrip(b'\0').decode().split('\0')
        if (identify(launch.pid, argv, rom, core) != launch
                or (proc / 'exe').readlink().as_posix() != '/usr/bin/retroarch'
                or start_ticks(proc) != ticks):
            return None
        return launch.pid, ticks
    except (OSError, ValueError):
        return None

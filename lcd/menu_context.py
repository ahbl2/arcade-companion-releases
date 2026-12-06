"""Private restart receipt for a menu observed before a native transition."""
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from events import Event
from runtime_evidence import start_ticks
from runtime_health import boot_id


def frontend_generation(proc=Path('/proc')):
    identities = []
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            if (entry / 'exe').readlink() == Path('/usr/bin/emulationstation'):
                identities.append([boot_id(proc), int(entry.name), start_ticks(entry)])
        except (OSError, ValueError):
            continue
    return identities[0] if len(identities) == 1 else None


def snapshot_stamp(path):
    stat = Path(path).stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


class MenuContext:
    def __init__(self, path, statefile, generation=frontend_generation):
        self.path = path
        self.statefile = Path(statefile).resolve()
        self.generation = generation

    def identify(self):
        try:
            return self.generation()
        except (OSError, ValueError):
            return None

    def anchor(self, raw, generation):
        if generation is None:
            return None
        try:
            before = snapshot_stamp(self.statefile)
            with self.statefile.open() as stream:
                snapshot = stream.read(65537)
            if snapshot != raw or snapshot_stamp(self.statefile) != before:
                return None
            return [generation, str(self.statefile), before, sha256(raw.encode()).hexdigest()]
        except (OSError, UnicodeError, ValueError):
            return None

    def restore(self, anchor, *, clip_history=False):
        if anchor is None:
            return None
        try:
            with self.path.open() as stream:
                record = json.loads(stream.read(65537))
            previous = record['anchor']
            menu = Event(**record['menu'])
            if previous == anchor and menu.kind in ('browse', 'system'):
                return menu, 'snapshot'
            if (clip_history and record.get('browseHistory') is True
                    and menu.kind == 'browse' and menu.path
                    and previous[:2] == anchor[:2]
                    and previous[2][:2] == anchor[2][:2]
                    and previous[2][3] <= anchor[2][3]
                    and previous[2][4] <= anchor[2][4]):
                return menu, 'browse-history'
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            pass
        return None

    def save(self, anchor, menu, *, browse_history=False):
        scratch = None
        try:
            if anchor is None or menu is None:
                self.path.unlink(missing_ok=True)
                return
            with NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False) as stream:
                scratch = Path(stream.name)
                json.dump({'anchor': anchor, 'menu': asdict(menu),
                           'browseHistory': browse_history}, stream)
            scratch.replace(self.path)
        except OSError:
            pass
        finally:
            if scratch is not None:
                try:
                    scratch.unlink(missing_ok=True)
                except OSError:
                    pass

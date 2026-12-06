"""Native local MQTT adapter. Queue/coalescing inspired by Dynquee (MIT);
no framebuffer or external display scripts. Explicit invocation only."""
import os,signal,subprocess,time,select
from collections import deque
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from tempfile import NamedTemporaryFile
from companion_picker import PickerHTTP
from browse_render import BrowseQR
from foundation import connect,ROOT
from service import Service
from native_theme import selected_theme, theme_system_id
from menu_context import MenuContext, snapshot_stamp
from transport import PNG
from runtime_health import Heartbeat
from events import CLIP_EXIT_ACTIONS, MENU_ACTIONS, parse, Event, state_fields, ROM_PREFIXES
from runtime_evidence import find,process_generation
TOPIC='Recalbox/EmulationStation/Event'
def read_state(statefile):
    try:
        with Path(statefile).open() as stream:
            raw = stream.read(65537)
    except (OSError, UnicodeError):
        return ''
    return raw if len(raw) <= 65536 else ''


def snapshot(statefile, action):
    raw = read_state(statefile)
    fields = state_fields(raw)
    return parse(raw) if fields.get('Action') == action else None


def reconcile(service, statefile, probe=find, *, raw=None):
    # A historical launch snapshot alone is not proof a game is running.
    event = parse(read_state(statefile) if raw is None else raw)
    if event and event.kind == 'launch' and event.emulator == 'libretro' and probe(event.path,event.core):
        service.accept(event)
    elif service.state.mode == 'play' and (
            (event and event.kind in ('clip', 'clip_exit', 'wake', 'idle'))
            or probe(service.state.path, service.core)):
        return
    elif event and event.kind == 'exit':
        if service.state.mode == 'play':
            service.accept(event)
        else:
            service.accept(Event('welcome'))
    elif event and event.kind in ('browse', 'system', 'clip', 'idle', 'clip_exit', 'wake'):
        if service.state.mode == 'play':
            service.accept(Event('welcome'))
        service.accept(event)
    else:
        service.accept(Event('welcome'))


def consume(service,statefile,action):
    event=snapshot(statefile,action)
    return service.accept(event) if event else False
class Debouncer:
    def __init__(self,service,delay=.25,*,statefile=None):
        self.service=service;self.delay=delay;self.pending=None
        self.statefile=statefile
    def accept(self,event,now):
        if event is None:return
        if event.kind in ('browse','system'):
            if self.statefile is not None:
                if self.service.state.mode == 'clip' or self.service.awaiting_menu:
                    self.pending = None
                    self.service.accept(event)
                    return
                # Keep observed ES context even if sleep preempts its frame.
                self.service.remember_menu(event)
            self.pending=(now+self.delay,event)
        else:
            self.pending=None
            self.service.accept(event)
    def tick(self,now):
        if self.pending and now>=self.pending[0]:
            _,event=self.pending;self.pending=None
            if self.statefile is None or event == parse(read_state(self.statefile)):
                self.service.accept(event)
                return 'debounce-rendered'
            return 'debounce-snapshot-superseded'


# The owner traces return to the game list within 954 ms of endgame.
# A matching Favorites notification follows the exact selection 186 ms later.
EXIT_TO_BROWSE = 1.5
BROWSE_TO_COLLECTION = .25


def favorites_snapshot(fields):
    return (fields.get('Action') == 'systembrowsing'
            and fields.get('SystemId') == 'favorites'
            and fields.get('ActionData') == 'Favorites'
            and fields.get('State') == 'selected'
            and fields.get('GamePath') == '')


def favorites_return(menu):
    system = theme_system_id(menu.system)
    if menu.kind != 'browse' or not menu.path:
        return False
    # A collection row can carry the game's native system instead of Favorites.
    return system in ('', 'favorites') or any(
        menu.path.startswith(prefix + system + '/') for prefix in ROM_PREFIXES)


class NativeTransitions:
    """Consume the latest native snapshot even when its MQTT event was missed."""
    def __init__(self, debounce, trace=None, *, probe=find, context=None):
        self.debounce = debounce
        self.trace = trace
        self.probe = probe
        self.context = context
        self.generation = None
        self.last_raw = None
        self.launch_check_at = None
        self.suppressed_idle = None
        self.verified_launch = None
        self.before_launch = None
        self.recent_exit = None
        self.collection_until = None
        self.held_snapshot = None
        self.historical_menu = False
        self.startup_pending = True

    def decision(self, reason, action, fields, event, generation, receipt_source=None):
        if self.trace is None:
            return
        service = self.debounce.service
        menu = service.menu_event
        pending = self.debounce.pending
        self.trace(action, fields, event, decision=reason, mode=service.state.mode,
                   awaitingMenu=service.awaiting_menu,
                   pending=[pending[1].kind, pending[1].path[:512]] if pending else None,
                   retainedMenu=[menu.kind, menu.system[:128], menu.path[:512]] if menu else None,
                   displayedPath=service.state.path[:512],
                   historicalMenu=self.historical_menu, displayedAsHistory=service.rendered_menu_history,
                   exitGuardUntil=self.recent_exit[0] if self.recent_exit else None,
                   collectionGuardUntil=self.collection_until,
                   heldStamp=self.held_snapshot[1] if self.held_snapshot else None,
                   generation=generation, receiptSource=receipt_source)

    def tick(self, now):
        reason = self.debounce.tick(now)
        if reason:
            fields = state_fields(self.last_raw or '')
            self.decision(reason, None, fields, parse(self.last_raw or ''), 'not-probed')

    def accept(self, raw, now, action=None, *, startup=False, reconnect=False):
        changed = raw != self.last_raw
        retry_launch = self.launch_check_at is not None and now >= self.launch_check_at
        forced = startup or reconnect or action is not None or retry_launch
        if not (changed or forced or self.held_snapshot is not None or self.suppressed_idle is not None):
            return
        fields = state_fields(raw)
        collection = favorites_snapshot(fields)
        stamp = None
        idle_hint = action == 'wakeup' or action in CLIP_EXIT_ACTIONS
        if (collection or idle_hint or self.suppressed_idle is not None) and self.debounce.statefile is not None:
            try:
                path = self.debounce.statefile
                before = snapshot_stamp(path)
                if raw == read_state(path) and before == snapshot_stamp(path):
                    stamp = before
            except OSError:
                pass
        held = (raw, stamp)
        suppressed = self.suppressed_idle
        event = parse(raw)
        if suppressed is not None and event is not None:
            if raw != suppressed[0] or (stamp and suppressed[1] and stamp != suppressed[1]):
                self.suppressed_idle = None
                changed = True
        changed = changed or (collection and stamp is not None
                              and self.held_snapshot is not None and held != self.held_snapshot)
        if not (changed or forced):
            return
        service = self.debounce.service
        matched = action is not None and fields.get('Action') == action
        self.last_raw = raw

        anchor = None
        generation_outcome = 'not-probed'
        receipt_source = None

        def record(reason):
            self.decision(reason, action, fields, event, generation_outcome, receipt_source)

        first_snapshot = self.startup_pending and bool(event)
        if first_snapshot:
            self.startup_pending = False
        if self.context is not None and (changed or startup or reconnect or idle_hint or retry_launch):
            generation = self.context.identify()
            generation_outcome = 'unavailable'
            if generation is not None:
                generation_changed = self.generation is not None and generation != self.generation
                if generation_changed:
                    service.menu_event = None
                    self.suppressed_idle = None
                    self.historical_menu = False
                    self.debounce.pending = None
                    self.recent_exit = self.collection_until = self.held_snapshot = None
                    self.verified_launch = None
                    service.launch_event = None
                self.generation = generation
                anchor = self.context.anchor(raw, generation) if event else None
                generation_outcome = ('changed' if generation_changed else 'valid') + (
                    '-anchored' if anchor else '-anchor-unavailable')
            if first_snapshot and (collection or event.kind in ('clip', 'idle', 'launch', 'exit', 'clip_exit', 'wake')):
                # A racing startup read may qualify on the next clip snapshot.
                # Real menu input or leaving clip ends that startup opportunity.
                self.startup_pending = anchor is None and event.kind == 'clip'
                restored = self.context.restore(anchor, clip_history=event.kind == 'clip')
                if restored:
                    service.menu_event, receipt_source = restored
                    self.historical_menu = receipt_source == 'browse-history'
                if (collection and anchor and anchor[2] == stamp
                        and service.menu_event and favorites_return(service.menu_event)):
                    self.held_snapshot = held
                    service.accept(service.menu_event)
                    record('restored-held-snapshot')
                    return

        if action == 'rungame' and not matched and (not event or event.kind not in ('launch', 'exit')):
            self.before_launch = raw
            self.recent_exit = self.collection_until = self.held_snapshot = None
            self.debounce.pending = None
            service.suspend_qr()
            if self.context is not None:
                self.context.save(None, None)
            record('launch-awaiting-snapshot')
            return
        if event is None:
            self.launch_check_at = None
            self.debounce.pending = None
            service.suspend_qr()
            if startup:
                service.accept(Event('welcome'))
            elif idle_hint and self.before_launch is None and service.state.mode in ('clip', 'idle'):
                service.accept(Event('wake' if action == 'wakeup' else 'clip_exit'),
                               confirmed_browse=not self.historical_menu,
                               menu_history=self.historical_menu)
            record('native-snapshot-unavailable')
            return
        if (service.state.mode != 'play' and action in MENU_ACTIONS and not matched
                and event.kind in ('clip', 'idle', 'clip_exit', 'wake')):
            # MQTT gives only the action. The menu write may be pending or
            # already overwritten. The old cursor can no longer be relied on.
            service.menu_event = None
            self.historical_menu = False
            self.debounce.pending = None
            if self.context is not None:
                self.context.save(None, None)
            if service.awaiting_menu and service.state.mode in ('browse', 'system'):
                service.accept(Event('wake'), confirmed_browse=False)
            record('menu-notification-without-selection')
            if not changed:
                return
        if collection:
            if (self.held_snapshot is not None and raw == self.held_snapshot[0]
                    and (stamp is None or held == self.held_snapshot)):
                if stamp is not None and not service.qr_visible and service.menu_event:
                    service.accept(service.menu_event)
                record('held-favorites-duplicate')
                return
            if (self.collection_until is not None and now <= self.collection_until
                    and service.menu_event and favorites_return(service.menu_event)):
                self.debounce.pending = None
                if service.rendered_event != service.menu_event or service.awaiting_menu:
                    service.accept(service.menu_event)
                self.held_snapshot = held
                if self.context is not None and anchor and anchor[2] == stamp:
                    self.context.save(anchor, service.menu_event)
                record('held-conflicting-favorites')
                return

        self.held_snapshot = None
        if not changed and self.collection_until is not None and event and event.kind == 'browse':
            record('post-exit-browse-duplicate')
            return
        if changed:
            self.collection_until = None
            self.before_launch = None
        if self.before_launch is not None:
            record('awaiting-launch-or-wake-duplicate')
            return
        if idle_hint and not matched and event.kind in ('clip', 'idle', 'clip_exit'):
            # A lifecycle notification can arrive before ES rewrites the
            # file. Suppress that exact old sample, including identical polls.
            if action == 'wakeup' or self.suppressed_idle is None:
                self.suppressed_idle = held
                event = Event('wake' if action == 'wakeup' else 'clip_exit')
            else:
                return
        elif self.suppressed_idle is not None:
            record('awaiting-launch-or-wake-duplicate')
            return
        elif not (changed or matched or startup or retry_launch or reconnect or action == 'endgame'):
            return

        self.launch_check_at = None
        if event.kind not in ('browse', 'exit'):
            self.recent_exit = None
        if event.kind == 'launch':
            self.debounce.pending = None
            identity = event.path, event.core
            live = event.emulator == 'libretro' and self.probe(*identity)
            if live:
                self.verified_launch = identity
            elif self.verified_launch != identity:
                self.verified_launch = None
            if matched or live:
                service.accept(event)
            elif service.state.mode == 'play':
                service.suspend_qr()
            elif changed or startup:
                # Until the process is corroborated, the launch snapshot
                # supersedes browsing but cannot establish a gameplay session.
                service.accept(Event('idle'))
            if event.emulator == 'libretro' and not live:
                self.launch_check_at = now + .5
        elif startup and event.kind == 'exit':
            service.menu_event = service.exit_menu(event)
            service.accept(Event('wake'), confirmed_browse=False)
            if self.context is not None and anchor and service.menu_event is None:
                self.context.save(None, None)
        else:
            previous_menu = service.menu_event
            active = service.state.path, service.core
            launch = service.launch_event
            exit_notice = (action == 'endgame' and launch
                           and launch.emulator == 'libretro' and event.kind in ('browse', 'system'))
            if (event.kind in ('browse', 'system', 'clip_exit', 'wake')
                    and service.state.mode == 'play'
                    and (self.verified_launch == active or exit_notice)):
                if self.probe(*active):
                    # The menu write can win the race with process teardown.
                    self.verified_launch = active
                    self.launch_check_at = now + .5
                    record('menu-awaiting-game-process-exit')
                    return
                # A menu snapshot has overwritten endgame. The exit notice or
                # the previously witnessed process ending resolves the session.
                if event.kind in ('browse', 'system'):
                    service.accept(Event('exit', active[0]), return_menu=event)
                else:
                    service.accept(Event('exit', active[0]))
                self.recent_exit = (now + EXIT_TO_BROWSE, active[0])
            was_playing = service.state.mode == 'play'
            if self.historical_menu and event.kind in ('wake', 'clip_exit', 'exit'):
                self.debounce.pending = None
                service.accept(event, confirmed_browse=False, menu_history=True)
            else:
                self.debounce.accept(event, now)
            if event.kind in ('browse', 'system') and service.state.mode != 'play':
                self.historical_menu = False
            if event.kind == 'exit' and was_playing and service.state.mode != 'play':
                self.recent_exit = (now + EXIT_TO_BROWSE, event.path)
            elif event.kind == 'browse':
                if (self.recent_exit is not None and now <= self.recent_exit[0]
                        and event.path == self.recent_exit[1]
                        and service.menu_event == event
                        and favorites_return(event)):
                    self.collection_until = now + BROWSE_TO_COLLECTION
                self.recent_exit = None
            if service.state.mode != 'play':
                self.verified_launch = None

        if self.context is not None and event and (changed or startup or retry_launch or event.kind == 'wake'):
            if (event.kind == 'browse' and service.menu_event == event and event.path
                    and service.state.mode != 'play'):
                if anchor or previous_menu != event:
                    self.context.save(anchor, event, browse_history=True)
            elif event.kind == 'system':
                self.context.save(None, None)
            elif (anchor and not self.historical_menu and self.suppressed_idle is None
                  and (event.kind == 'launch' or service.state.mode != 'play')):
                self.context.save(anchor, service.menu_event)
        if changed or action is not None or startup or reconnect or retry_launch:
            if event and event.kind in ('wake', 'clip_exit'):
                reason = ('restored-menu-history' if self.historical_menu else 'restored-retained-menu'
                          if service.menu_event else 'menu-selection-unobserved')
            elif event and event.kind == 'browse' and self.collection_until is not None:
                reason = 'post-exit-browse-guard-armed'
            else:
                reason = 'debounce-queued' if self.debounce.pending else 'processed'
            record(reason)


class NativeTrace:
    def __init__(self, path=None):
        self.path = path
        self.records = deque(maxlen=128)
        self.write_error = False

    def __call__(self, action, fields, event, **decision):
        keys = ('Version', 'Action', 'ActionData', 'State', 'SystemId', 'System',
                'GamePath', 'IsFolder', 'ImagePath', 'ThumbnailPath', 'VideoPath', 'Favorite')
        record = {key: fields[key][:512] for key in keys if key in fields}
        record.update(monotonic=round(time.monotonic(), 3), mqtt=action[:128] if action else None,
                      parsed=event.kind if event else None, **decision)
        line = 'native-transition ' + json.dumps(record)
        if self.path is None:
            print(line, file=sys.stderr, flush=True)
            return
        self.records.append(line)
        scratch = None
        try:
            with NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False) as stream:
                scratch = Path(stream.name)
                stream.write('\n'.join(self.records) + '\n')
            scratch.replace(self.path)
            self.write_error = False
        except OSError as error:
            if not self.write_error:
                print(f'Native trace unavailable: {error}', file=sys.stderr)
            self.write_error = True
        finally:
            if scratch is not None:
                try:
                    scratch.unlink(missing_ok=True)
                except OSError:
                    pass


class Lines:
    def __init__(self):self.buffer=b'';self.discard=False
    def feed(self,chunk):
        self.buffer+=chunk
        lines=self.buffer.split(b'\n');self.buffer=lines.pop()
        if lines and self.discard:
            lines=lines[1:]
            self.discard=False
        if len(self.buffer)>4096 or self.discard:
            self.buffer=b''
            self.discard=True
        return [line.decode(errors='replace').strip() for line in lines if len(line)<=4096]
GUIDE_HELP=('Enter fighters for numbered choices, status for the current guide, '
            'or all to restore the full rotation after listing the fighters.')

class GuideTerminal:
    def __init__(self,service,generation=None):
        self.service=service
        self.generation=generation
        self.last_process=None
        self.menu=(None,())

    def sync_process(self):
        service=self.service
        session,_=service.character_options()
        if session is None:
            return True
        current=self.generation(service.state.path,service.core)
        if current is None:
            self.menu=(None,())
            return False
        if self.last_process and self.last_process[0]==session and self.last_process[1]!=current:
            event=Event('launch',service.state.path,service.core,'libretro',
                        service.system,service.system_name)
            service.accept(event,new_process=True)
            self.menu=(None,())
            session=service.state.session
        self.last_process=(session,current)
        return True

    def command(self,line):
        word=line.split(maxsplit=1)
        guide_request=(word and word[0] in ('fighters','fighter','status','all')
                       or line.isascii() and line.isdecimal())
        if self.generation is not None and guide_request and not self.sync_process():
            return 'Native launch unavailable. Enter fighters again when the game is ready.'
        if line=='fighters':
            self.menu=self.service.character_options()
            return guide_command(self.service,line)
        if line=='status':
            session,_=self.service.character_options()
            if session is None:
                return 'No verified fighter guides for the current game.'
            title=self.service.guide_pages.args[0]
            selection=self.service.character or 'All fighters'
            pending=' (display update pending)' if self.service.pending is not None else ''
            return f'{title} — {selection} — page {self.service.page_index+1}/{len(self.service.pages)}{pending}'
        if line=='all' or (line.isascii() and line.isdecimal()):
            session,choices=self.menu
            if session is None or self.service.character_options()!=self.menu:
                return 'Fighter choices are out of date. Enter fighters for the current list.'
            if line=='all':
                name=None
            else:
                number=int(line) if len(line)<=len(str(len(choices))) else 0
                if number<1 or number>len(choices):
                    return f'Choose a fighter from 1 to {len(choices)}, or enter all.'
                name=choices[number-1]
            if self.service.select_character(session,name):
                return f'Guide rotation: {name or "all fighters"}.'
        return guide_command(self.service,line)

def guide_command(service,line):
    words=line.split(maxsplit=2)
    if words==['fighters']:
        session,characters=service.character_options()
        if session is None:
            return 'No verified fighter guides for the current game.'
        choices='\n'.join(f'{index}. {name}' for index,name in enumerate(characters,1))
        return f'Fighters available for session {session}\n{choices}\nEnter a number or all.'
    if len(words)==3 and words[0]=='fighter':
        name=words[2].upper()
        if service.select_character(words[1],None if name=='ALL' else name):
            return f'Guide selection accepted for {name}.'
        return 'Selection unavailable. Run fighters to check the current session.'
    return GUIDE_HELP+' You can also enter fighter SESSION NAME.'

def run(service,statefile='/tmp/es_state.inf',guide_input=None,terminal=None,picker=None,
        heartbeat=None,stopping=lambda: False,trace=None,context=None):
    guide_lines=Lines()
    if terminal is None and guide_input is not None:
        terminal=GuideTerminal(service,process_generation)
    transitions = NativeTransitions(Debouncer(service, statefile=statefile), trace, context=context)
    while not stopping():
        proc = None
        transitions.debounce.pending = None
        lines = Lines()
        try:
            proc=subprocess.Popen(['mosquitto_sub','-h','127.0.0.1','-t',TOPIC],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,bufsize=0)
            starting = transitions.last_raw is None
            transitions.accept(read_state(statefile), time.monotonic(),
                               startup=starting, reconnect=not starting)
            state_check_at = favorite_check_at = 0
            while not stopping():
                readers=[proc.stdout] if guide_input is None else [proc.stdout,guide_input]
                readable,_,_=select.select(readers,[],[],.1)
                if proc.stdout in readable:
                    raw=os.read(proc.stdout.fileno(),4096)
                    if not raw:break
                    for action in lines.feed(raw):
                        transitions.accept(read_state(statefile), time.monotonic(), action)
                now = time.monotonic()
                if now >= state_check_at:
                    transitions.accept(read_state(statefile), now)
                    state_check_at = now + .1
                transitions.tick(now)
                if now >= favorite_check_at:
                    service.refresh_favorites()
                    favorite_check_at = now + 5
                service.tick()
                if heartbeat is not None:
                    heartbeat.update(service, proc.poll() is None)
                if picker is not None:
                    picker.drain()
                if guide_input is not None and guide_input in readable:
                    raw=os.read(guide_input,4096)
                    if not raw:
                        guide_input=None
                    for line in guide_lines.feed(raw):
                        print(terminal.command(line),flush=True)
        except OSError:pass
        finally:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:proc.wait(timeout=3)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()
        service.suspend_qr()
        if heartbeat is not None:
            heartbeat.update(service, False)
        until=time.monotonic()+2
        while not stopping() and time.monotonic()<until:
            if picker is not None:
                picker.drain()
            time.sleep(.1)
def output(kind,path, *, allow_usb=False, usb_keepalive=1):
    if kind=='png':return PNG(path)
    if kind=='usb':
        if not allow_usb:
            raise ValueError('--output usb requires --allow-usb')
        from usb_output import USBOutput
        return USBOutput(path, keepalive_seconds=usb_keepalive)
    raise ValueError('Unsupported output')
def main():
    import argparse
    from usb_output import keepalive_interval
    p=argparse.ArgumentParser()
    p.add_argument('--output',choices=('png','usb'),default='png')
    p.add_argument('--allow-usb',action='store_true',help='Authorize guarded physical LCD output')
    p.add_argument('--usb-keepalive', type=keepalive_interval, default=1, metavar='SECONDS')
    p.add_argument('--theme-root', type=Path, help='Installed Recalbox theme directory for native system artwork')
    p.add_argument('--theme-cache', type=Path, help='Staged Recalbox-next raster cache directory')
    p.add_argument('--all-games-art', type=Path, help='All Games raster beneath the LCD media directory')
    p.add_argument('--lcd-qr-config', type=Path, help='Locally generated QR asset and display settings')
    p.add_argument('--menu-context', type=Path, help='Private receipt for qualified ES menu recovery after restart')
    p.add_argument('--trace-native-path', type=Path, help='Keep the latest 128 native transitions in a private file')
    p.add_argument('--trace-native', action='store_true', help='Stream native transitions on stderr')
    p.add_argument('--png-path',default=str(ROOT/'previews'/'current.png'))
    p.add_argument('--health-path',type=Path,help='Opt-in monitor heartbeat in an existing private directory')
    p.add_argument('--guide-stdin',action='store_true',help='List and select fighter guides on this terminal')
    p.add_argument('--guide-web',type=int,metavar='PORT',help='Open a loopback fighter guide picker')
    a=p.parse_args()
    if a.guide_web is not None and (a.output!='png' or not 1024<=a.guide_web<=65535):
        p.error('--guide-web requires PNG output and a port between 1024 and 65535')
    if a.output == 'usb' and not a.allow_usb:
        p.error('--output usb requires --allow-usb')
    if a.health_path is not None and a.health_path.resolve() == Path(a.png_path).resolve():
        p.error('Heartbeat and PNG paths must be different')
    browse_qr = None
    if a.lcd_qr_config is not None:
        output_paths = [Path(a.png_path).resolve(), (ROOT / 'controls.sqlite').resolve()]
        if a.health_path is not None:
            output_paths.append(a.health_path.resolve())
        if a.lcd_qr_config.resolve() in output_paths:
            p.error('LCD QR configuration must be separate from runtime outputs')
        try:
            browse_qr = BrowseQR.load(a.lcd_qr_config)
        except (OSError, ValueError) as error:
            print(f'LCD QR disabled: {error}', file=sys.stderr)
    if a.trace_native_path is not None and a.trace_native_path.resolve() in {
            Path(path).resolve() for path in (a.png_path, a.health_path, a.lcd_qr_config, a.menu_context,
                                              ROOT / 'controls.sqlite', ROOT / 'supervisor.lock',
                                              '/tmp/es_state.inf') if path is not None}:
        p.error('Native trace requires a separate private path')
    if a.menu_context is not None and a.menu_context.resolve() in {
            Path(path).resolve() for path in (a.png_path, a.health_path, a.lcd_qr_config,
                                              ROOT / 'controls.sqlite', ROOT / 'supervisor.lock',
                                              '/tmp/es_state.inf') if path is not None}:
        p.error('Menu context requires a separate private path')
    heartbeat = Heartbeat(a.health_path) if a.health_path is not None else None
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    display=output(a.output,a.png_path,allow_usb=a.allow_usb,usb_keepalive=a.usb_keepalive)
    db=connect(ROOT/'controls.sqlite')
    theme_root, theme_region = selected_theme(a.theme_root)
    service=Service(db,display,theme_root=theme_root,theme_region=theme_region,theme_cache=a.theme_cache, all_games_art=a.all_games_art, browse_qr=browse_qr)
    try:
        if a.guide_stdin:
            print(guide_command(service,''),flush=True)
        terminal=GuideTerminal(service,process_generation) if a.guide_stdin or a.guide_web is not None else None
        listener=PickerHTTP(a.guide_web,terminal) if a.guide_web is not None else nullcontext()
        with listener as picker:
            if picker is not None:
                print(f'Fighter guide picker: {picker.address}',flush=True)
            run(service,guide_input=0 if a.guide_stdin else None,terminal=terminal,picker=picker,
                heartbeat=heartbeat,stopping=lambda: stopping,
                trace=NativeTrace(a.trace_native_path) if a.trace_native or a.trace_native_path else None,
                context=MenuContext(a.menu_context, '/tmp/es_state.inf') if a.menu_context else None)
    finally:
        try:
            if hasattr(display,'close'):display.close()
        finally:db.close()
if __name__=='__main__':main()

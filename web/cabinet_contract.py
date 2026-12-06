"""Offline translation of captured ES and process inputs. No file or network probes."""
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
import time

from maintenance_admission import MAX_STATUS_AGE, Observation as MaintenanceObservation

from launch import LaunchError
from native_launch import (
    Generation, Observation, RunEvent, RunningGame, Target, encode_start,
    valid_generation, valid_target,
)

NATIVE_ENDPOINT = ('127.0.0.1', 1337)
ES_EXE = '/usr/bin/emulationstation'
RETROARCH = '/usr/bin/retroarch'


@dataclass(frozen=True)
class ProcessSample:
    generation: Generation
    exe: str
    cmdline: bytes = b''


@dataclass(frozen=True)
class EventSample:
    frontend: Generation
    observed_ns: int
    data: bytes


@dataclass(frozen=True)
class CabinetSample:
    sampled_ns: int
    boot_ticks: int
    frontend: ProcessSample
    es_state: bytes
    healthy: bool
    # A trusted collector must enumerate all emulator candidates, including
    # unsupported ones. None denotes an incomplete probe.
    emulator_candidates: tuple[ProcessSample, ...] | None
    effective_target: Target | None = None
    event: EventSample | None = None


def parse_es_state(raw):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= 65536:
        raise ValueError('invalid ES state size')
    fields = {}
    for line in raw.decode('utf-8').split('\n'):
        line = line.removesuffix('\r')
        if not line:
            continue
        key, sep, value = line.partition('=')
        if not sep or not re.fullmatch(r'[A-Za-z][A-Za-z0-9]*', key) or key in fields:
            raise ValueError('invalid ES state field')
        fields[key] = value
    if fields.get('Version') != '2.0' or 'Action' not in fields:
        raise ValueError('unsupported ES state')
    return fields


@dataclass(frozen=True)
class ActivityEvidence:
    """Point-in-time ES hints. None means the witness is unavailable."""
    action: str | None = None
    demo: bool | None = None
    last_input_at: float | None = None
    scraper_or_update: bool | None = None


def activity_evidence(raw):
    """Translate retained ES v2 bytes without inferring idle or process absence."""
    try:
        action = parse_es_state(raw)['Action']
    except ValueError:
        return ActivityEvidence()
    if action not in ('systembrowsing', 'gamelistbrowsing', 'rungame', 'endgame',
                      'startgameclip', 'sleep'):
        return ActivityEvidence()
    return ActivityEvidence(action, demo=True if action == 'startgameclip' else None)


def _run_identity(fields):
    rom = fields.get('GamePath')
    if (fields.get('Action') != 'rungame' or fields.get('IsFolder') != '0'
            or fields.get('ActionData') != rom or fields.get('Emulator') != 'libretro'):
        return None
    target = Target(fields.get('SystemId'), rom, 'retroarch', fields.get('Core'))
    return target if valid_target(target) else None


def _identify_process(process, target):
    raw = process.cmdline
    if process.exe != RETROARCH or not 0 < len(raw) <= 65536 or not raw.endswith(b'\0'):
        raise ValueError('unsupported emulator process')
    argv = raw[:-1].decode('utf-8').split('\0')
    if argv[0] != RETROARCH or argv[-1] != target.rom or len(argv) % 2:
        raise ValueError('unexpected RetroArch arguments')
    pairs = list(zip(argv[1:-1:2], argv[2:-1:2]))
    options = dict(pairs)
    if (len(options) != len(pairs)
            or options.keys() - {'-L', '--config', '--appendconfig', '--set-shader'}
            or options.get('-L') != f'/usr/lib/libretro/{target.core}_libretro.so'):
        raise ValueError('unexpected RetroArch options')
    paths = [options.get('--config', '')]
    if '--appendconfig' in options:
        paths.extend(options['--appendconfig'].split('|'))
    if any(not path.startswith('/') or '..' in PurePosixPath(path).parts for path in paths):
        raise ValueError('invalid config paths')
    shader = options.get('--set-shader', '0')
    if not shader.isascii() or not shader.isdecimal():
        raise ValueError('invalid shader argument')
    return RunningGame(target, process.generation)


def build_observation(sample):
    frontend = sample.frontend.generation
    healthy = sample.healthy is True and sample.frontend.exe == ES_EXE
    state = 'unknown'
    processes = None
    event = None
    try:
        fields = parse_es_state(sample.es_state)
        action = fields['Action']
        if action == 'systembrowsing' and fields.get('State') == 'selected':
            state = 'browsing'
        elif (action == 'gamelistbrowsing' and fields.get('IsFolder') == '0'
              and valid_target(Target(fields.get('SystemId'), fields.get('GamePath'), 'unknown', 'unknown'))):
            state = 'browsing'
        elif action in ('rungame', 'endgame', 'startgameclip', 'sleep'):
            state = action

        candidates = sample.emulator_candidates
        if isinstance(candidates, tuple) and not candidates:
            processes = ()
        identity = _run_identity(fields)
        if identity and isinstance(candidates, tuple) and len(candidates) == 1:
            process, = candidates
            gen = process.generation
            if (gen.boot_id == frontend.boot_id and gen.pid != frontend.pid
                    and valid_generation(gen, sample.boot_ticks)):
                processes = (_identify_process(process, identity),)
        supplied = sample.event
        if (identity and supplied and supplied.frontend == frontend
                and type(supplied.observed_ns) is int and 0 <= supplied.observed_ns <= sample.sampled_ns
                and _run_identity(parse_es_state(supplied.data)) == identity):
            event = RunEvent(identity, frontend, supplied.observed_ns)
    except (ValueError, TypeError, AttributeError):
        healthy = False
    return Observation(sample.sampled_ns, sample.boot_ticks, frontend, healthy, state,
                       processes, sample.effective_target, event)


@dataclass(frozen=True)
class MaintenanceWitness:
    """Accepted collector evidence in the same monotonic clock as CabinetSample."""
    frontend: Generation
    sampled_ns: int
    activity_generation: int
    input_healthy: bool
    last_input_ns: int
    launching: bool
    demo: bool
    navigating: bool
    scraper_or_update: bool


class MaintenanceObserver:
    """Combine native browsing/process evidence with independent activity coverage."""

    def __init__(self, collect, *, clock=time.monotonic_ns, now=time.time):
        self.collect = collect
        self.clock = clock
        self.now = now
        self.previous = None
        self.since = None
        self.generation = 0

    def __call__(self):
        try:
            sample, witness = self.collect()
            observed = build_observation(sample)
            now_ns, now = self.clock(), self.now()
            limit = MAX_STATUS_AGE * 1_000_000_000
            if (observed.healthy is not True or observed.state != 'browsing'
                    or observed.emulators != () or not valid_generation(observed.frontend, observed.boot_ticks)
                    or type(witness) is not MaintenanceWitness or witness.frontend != observed.frontend
                    or any(type(value) is not int for value in (
                        observed.sampled_ns, witness.sampled_ns, witness.last_input_ns, witness.activity_generation))
                    or witness.activity_generation < 0
                    or not 0 <= now_ns - observed.sampled_ns <= limit
                    or not 0 <= now_ns - witness.sampled_ns <= limit
                    or not 0 <= witness.last_input_ns <= witness.sampled_ns
                    or witness.input_healthy is not True or any(flag is not False for flag in (
                        witness.launching, witness.demo, witness.navigating, witness.scraper_or_update))):
                raise ValueError('Activity coverage unavailable')
        except (OSError, ValueError, TypeError, AttributeError):
            self.previous = None
            return None
        sampled_ns = min(observed.sampled_ns, witness.sampled_ns)
        identity = observed.frontend, sample.es_state, witness.activity_generation, witness.last_input_ns
        if (self.previous is None or identity != self.previous[0]
                or not 0 <= sampled_ns - self.previous[1] <= limit):
            self.generation += 1
            self.since = max(sampled_ns, witness.last_input_ns)
        self.previous = identity, sampled_ns
        return MaintenanceObservation(now - (now_ns - sampled_ns) / 1e9,
                                      now - (now_ns - self.since) / 1e9,
                                      self.generation, True, False, False, False, False, False)


class BoundaryTransport:
    """Revalidate dispatch against a new observation before emitting it."""
    def __init__(self, observe, clock, *, max_age_ns=250_000_000):
        self.observe = observe
        self.clock = clock
        self.max_age_ns = max_age_ns

    def __call__(self, request):
        sample = self.observe(request.target)
        now = self.clock()
        if (now >= request.expires_ns or not 0 <= now - sample.sampled_ns < self.max_age_ns
                or sample.sampled_ns <= request.preflight_ns or sample.boot_ticks < request.boot_ticks
                or sample.healthy is not True or sample.frontend != request.frontend
                or not valid_generation(sample.frontend, sample.boot_ticks)
                or sample.state != 'browsing' or sample.emulators != ()
                or sample.run_event is not None or sample.effective_target != request.target):
            raise LaunchError(503, 'state-unknown')
        payload = encode_start(request.target)
        if request.payload != payload:
            raise ValueError('dispatch payload disagrees with target')
        self.emit(payload, request.expires_ns)


class RecordingTransport(BoundaryTransport):
    """Record would-be datagrams without opening a socket."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.datagrams = []

    def emit(self, payload, expires_ns):
        self.datagrams.append((NATIVE_ENDPOINT, payload))

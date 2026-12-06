"""Isolated native launch contract. Providers must be injected explicitly."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
from threading import Lock
from time import monotonic_ns, sleep
from typing import Callable
from uuid import uuid4

from launch import LaunchError


@dataclass(frozen=True)
class Generation:
    boot_id: str
    pid: int
    start_ticks: int


@dataclass(frozen=True)
class Target:
    system: str
    rom: str
    emulator: str
    core: str


@dataclass(frozen=True)
class RunningGame:
    target: Target
    generation: Generation


@dataclass(frozen=True)
class RunEvent:
    target: Target
    frontend: Generation
    observed_ns: int


@dataclass(frozen=True)
class Observation:
    sampled_ns: int
    boot_ticks: int
    frontend: Generation
    healthy: bool
    state: str
    # None means the process probe could not establish the process set.
    emulators: tuple[RunningGame, ...] | None
    effective_target: Target | None = None
    run_event: RunEvent | None = None
    settled_attempt: str | None = None


@dataclass(frozen=True)
class Dispatch:
    attempt: str
    payload: bytes
    target: Target
    frontend: Generation
    expires_ns: int
    preflight_ns: int
    boot_ticks: int


@dataclass(frozen=True)
class Pending:
    game_id: str
    request: Dispatch
    started_ns: int
    boot_ticks: int


def valid_target(target):
    if not isinstance(target, Target):
        return False
    if any(not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]+', value)
           for value in (target.system, target.emulator, target.core)):
        return False
    rom = target.rom
    if not isinstance(rom, str) or not rom.isprintable() or '|' in rom:
        return False
    path = PurePosixPath(rom)
    return path.root == '/' and len(path.parts) > 1 and '..' not in path.parts and str(path) == rom


def valid_generation(generation, boot_ticks):
    return (isinstance(generation, Generation)
            and isinstance(generation.boot_id, str) and bool(generation.boot_id)
            and type(generation.pid) is int and generation.pid > 0
            and type(generation.start_ticks) is int and 0 <= generation.start_ticks <= boot_ticks)


def encode_start(target):
    """Candidate one-datagram payload from the archived FBNeo request text."""
    if not valid_target(target):
        raise ValueError('invalid native target')
    return f'START|{target.system}|{target.rom}'.encode('utf-8')


class NativeLaunchBroker:
    def __init__(self, active_targets, enablelist, *,
                 observe: Callable[[Target], Observation],
                 send: Callable[[Dispatch], None],
                 clock=monotonic_ns, max_age_ns=250_000_000, journal=None,
                 confirmation_window_ns=0, pause=sleep):
        if type(max_age_ns) is not int or max_age_ns <= 0:
            raise ValueError('invalid observation age')
        if type(confirmation_window_ns) is not int or not 0 <= confirmation_window_ns <= 2_000_000_000:
            raise ValueError('invalid confirmation window')
        self._targets = {}
        for game_id, target in enablelist.items():
            if not valid_target(target) or active_targets.get(game_id) != (target.system, target.rom):
                raise ValueError('enablelist target must match active catalog')
            self._targets[game_id] = target
        self._observe = observe
        self._send = send
        self._clock = clock
        self._max_age_ns = max_age_ns
        self._journal = journal
        self._confirmation_window_ns = confirmation_window_ns
        self._pause = pause
        self._lock = Lock()
        self._pending = None
        self._uncertain_since = None
        self._last_sample = None

    @contextmanager
    def _flight(self):
        if not self._lock.acquire(blocking=False):
            raise LaunchError(409, 'busy')
        try:
            if self._journal is None:
                yield
            else:
                with self._journal.lock():
                    self._pending, self._uncertain_since, self._last_sample = self._journal.read()
                    yield
        finally:
            self._lock.release()

    def _save(self):
        if self._journal is not None:
            self._journal.write(self._pending, self._uncertain_since, self._last_sample)

    def _sample(self, target):
        try:
            sample = self._observe(target)
        except Exception:
            raise LaunchError(503, 'state-unknown') from None
        now = self._clock()
        if (not isinstance(sample, Observation) or sample.healthy is not True
                or type(sample.sampled_ns) is not int
                or not 0 <= now - sample.sampled_ns < self._max_age_ns
                or type(sample.boot_ticks) is not int
                or not valid_generation(sample.frontend, sample.boot_ticks)
                or not isinstance(sample.emulators, tuple)):
            raise LaunchError(503, 'state-unknown')
        previous = self._last_sample
        if previous is not None and (
            sample.frontend.boot_id == previous.frontend.boot_id
            and (sample.sampled_ns <= previous.sampled_ns
                 or sample.boot_ticks < previous.boot_ticks
                 or sample.frontend.start_ticks < previous.frontend.start_ticks)
        ):
            raise LaunchError(503, 'state-unknown')
        self._last_sample = Observation(sample.sampled_ns, sample.boot_ticks, sample.frontend,
                                        True, 'watermark', ())
        self._save()
        return sample

    def _confirmed(self, sample, pending):
        request = pending.request
        event = sample.run_event
        if (sample.frontend != request.frontend or sample.state != 'rungame'
                or not isinstance(event, RunEvent) or event.frontend != request.frontend
                or type(event.observed_ns) is not int
                or not pending.started_ns < event.observed_ns <= sample.sampled_ns
                or event.target != request.target or len(sample.emulators) != 1):
            return False
        game = sample.emulators[0]
        return (isinstance(game, RunningGame) and game.target == request.target
                and valid_generation(game.generation, sample.boot_ticks)
                and game.generation.boot_id == request.frontend.boot_id
                and game.generation.pid != request.frontend.pid
                and pending.boot_ticks < game.generation.start_ticks)

    def _finish(self, pending):
        self._pending = None
        self._uncertain_since = None
        self._save()
        return {'state': 'confirmed', 'id': pending.game_id}

    def launch(self, game_id):
        target = self._targets.get(game_id) if isinstance(game_id, str) else None
        if target is None:
            raise LaunchError(404, 'unknown-game')
        with self._flight():
            if self._pending is not None:
                raise LaunchError(503, 'state-unknown')
            sample = self._sample(target)
            if sample.state == 'rungame' or sample.emulators:
                raise LaunchError(409, 'busy')
            if sample.state != 'browsing' or sample.run_event is not None:
                raise LaunchError(503, 'state-unknown')
            if sample.effective_target != target:
                raise LaunchError(409, 'target-mismatch')
            payload = encode_start(target)
            request = Dispatch(uuid4().hex, payload, target, sample.frontend,
                               sample.sampled_ns + self._max_age_ns,
                               sample.sampled_ns, sample.boot_ticks)
            started = self._clock()
            if started >= request.expires_ns:
                raise LaunchError(503, 'state-unknown')
            pending = Pending(game_id, request, started, sample.boot_ticks)
            self._pending = pending
            self._uncertain_since = started
            self._save()
            if self._journal is not None and self._clock() >= request.expires_ns:
                self._pending = self._uncertain_since = None
                self._save()
                raise LaunchError(503, 'state-unknown')
            try:
                self._send(request)
                confirmed = self._await_confirmation(target, pending)
            except Exception:
                # The send may have taken effect even when the provider raised.
                confirmed = False
            if confirmed:
                return self._finish(pending)
            self._uncertain_since = self._clock()
            self._save()
            raise LaunchError(504, 'unconfirmed')

    def _await_confirmation(self, target, pending):
        if not self._confirmation_window_ns:
            return self._confirmed(self._sample(target), pending)
        deadline = self._clock() + self._confirmation_window_ns
        # Partial evidence can precede the full event/process witness.
        while self._clock() < deadline:
            try:
                sample = self._sample(target)
                if self._clock() < deadline and self._confirmed(sample, pending):
                    return True
            except LaunchError as error:
                if error.code != 'state-unknown':
                    raise
            self._pause(0.05)
        return False

    def reconcile(self):
        with self._flight():
            pending = self._pending
            if pending is None:
                return {'state': 'clear'}
            sample = self._sample(pending.request.target)
            if self._confirmed(sample, pending):
                return self._finish(pending)
            # Idle alone does not rule out delayed delivery or a queued launch.
            same_boot = sample.frontend.boot_id == pending.request.frontend.boot_id
            if ((not same_boot or sample.sampled_ns > self._uncertain_since)
                    and sample.state == 'browsing'
                    and not sample.emulators and sample.run_event is None
                    and sample.settled_attempt == pending.request.attempt):
                self._pending = None
                self._uncertain_since = None
                self._save()
                return {'state': 'clear'}
            raise LaunchError(503, 'state-unknown')

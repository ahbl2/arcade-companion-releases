"""Explicitly injected FBNeo pilot. No installed witness is assumed."""
from collections import deque
import hmac
import os
import re
import socket
import stat
from pathlib import Path
from threading import Lock
from time import monotonic, monotonic_ns, sleep

from cabinet_contract import NATIVE_ENDPOINT, BoundaryTransport, CabinetSample, build_observation
from launch import LaunchError
from launch_journal import LaunchJournal
from native_launch import NativeLaunchBroker, Target

PILOT = frozenset(Target('fbneo', f'/recalbox/share/roms/fbneo/{name}.zip',
                         'retroarch', 'fbneo') for name in ('mk3', 'umk3'))
MAX_AGE_NS = 250_000_000
PIN = re.compile(r'[0-9]{12}')


def pilot_targets(active):
    reviewed = {}
    for target in PILOT:
        ids = [game_id for game_id, pair in active.items()
               if pair == (target.system, target.rom)]
        if len(ids) == 1:
            reviewed[ids[0]] = target
    return reviewed


class BoundedObserver:
    """Adapt a trusted collector that honors an absolute monotonic deadline.

    A collector must independently witness selection, process coverage and
    event timing. Invalid or late evidence cannot authorize a dispatch.
    """
    def __init__(self, collect, clock=monotonic_ns):
        self.collect, self.clock = collect, clock

    def __call__(self, target):
        started = self.clock()
        deadline = started + MAX_AGE_NS
        sample = self.collect(target, deadline)
        now = self.clock()
        if (now >= deadline or not isinstance(sample, CabinetSample)
                or type(sample.sampled_ns) is not int or not started <= sample.sampled_ns <= now
                or not isinstance(sample.emulator_candidates, tuple)
                or len(sample.emulator_candidates) > 16):
            raise LaunchError(503, 'state-unknown')
        return build_observation(sample)


class LoopbackTransport(BoundaryTransport):
    """One nonblocking UDP datagram to the fixed native destination."""
    def emit(self, payload, expires_ns):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.setblocking(False)
            if self.clock() >= expires_ns:
                raise LaunchError(503, 'state-unknown')
            if udp.sendto(payload, NATIVE_ENDPOINT) != len(payload):
                raise OSError('Incomplete native UDP send')


class OperatorPilot:
    """Per-request PIN and global admission budget. No browser session or cookie."""
    def __init__(self, broker, targets, pin, guard, *, clock=monotonic):
        if not isinstance(pin, str) or not PIN.fullmatch(pin):
            raise ValueError('Pilot requires a randomly generated 12-digit operator PIN')
        self.broker, self.targets, self.guard = broker, frozenset(targets), guard
        self._pin = pin
        self._flight = Lock()
        self._clock, self._attempts, self._lock = clock, deque(), Lock()

    def launch(self, game_id, headers):
        with self._lock:
            now = self._clock()
            while self._attempts and now - self._attempts[0] >= 60:
                self._attempts.popleft()
            if len(self._attempts) >= 5:
                raise LaunchError(429, 'rate-limit')
            self._attempts.append(now)
        pin = headers[0] if len(headers) == 1 else ''
        if not PIN.fullmatch(pin) or not hmac.compare_digest(pin, self._pin):
            raise LaunchError(401, 'authentication')
        if game_id not in self.targets:
            raise LaunchError(404, 'unknown-game')
        if not self._flight.acquire(blocking=False):
            raise LaunchError(409, 'busy')
        try:
            # The installed witness must exclude competing native starts for
            # this request, including queued controller and demo starts.
            with self.guard(game_id) as admitted:
                if admitted is not True:
                    raise LaunchError(503, 'state-unknown')
                return self.broker.launch(game_id)
        except OSError:
            raise LaunchError(503, 'state-unknown') from None
        finally:
            self._flight.release()


def installed_pilot(active, *, pin, accept_plaintext, collect, guard, journal_directory):
    """Build only for an explicitly supplied, reviewed installed integration."""
    if (accept_plaintext is not True or os.geteuid() == 0
            or not PIN.fullmatch(pin if isinstance(pin, str) else '')
            or not callable(collect) or not callable(guard)):
        raise ValueError('Pilot requires explicit plaintext consent, PIN and unprivileged installed witnesses')
    directory = Path(journal_directory).absolute()
    resolved = directory.resolve()
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or directory != resolved
            or Path('/recalbox/share') in (resolved, *resolved.parents)):
        raise ValueError('Pilot requires a private Pi-local journal directory outside the share')
    targets = pilot_targets(active)
    observer = BoundedObserver(collect, monotonic_ns)
    broker = NativeLaunchBroker(active, targets, observe=observer,
                                send=LoopbackTransport(observer, monotonic_ns), clock=monotonic_ns,
                                journal=LaunchJournal(directory),
                                confirmation_window_ns=2_000_000_000, pause=sleep)
    return OperatorPilot(broker, targets, pin, guard)

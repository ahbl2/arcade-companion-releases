"""Private, cabinet-scoped launch journal for Linux fixture runs."""
from contextlib import contextmanager
from dataclasses import asdict
import fcntl
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from launch import LaunchError
from native_launch import Dispatch, Generation, Observation, Pending, Target, encode_start, valid_generation


class LaunchJournal:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.state = self.directory / 'launch.json'

    @contextmanager
    def lock(self):
        try:
            with (self.directory / 'launch.lock').open('ab') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise LaunchError(409, 'busy') from None
                yield
        except OSError:
            raise LaunchError(503, 'state-unknown') from None

    def read(self):
        try:
            with self.state.open('rb') as file:
                raw = file.read(65537)
        except FileNotFoundError:
            return None, None, None
        try:
            if len(raw) > 65536:
                raise ValueError
            data = json.loads(raw)
            if data['version'] != 1:
                raise ValueError
            sample = data['watermark']
            boot_ticks = sample['boot_ticks']
            frontend = Generation(**sample['frontend'])
            sampled = sample['sampled_ns']
            if (type(sampled) is not int or sampled < 0 or type(boot_ticks) is not int
                    or not valid_generation(frontend, boot_ticks)):
                raise ValueError
            watermark = Observation(sampled, boot_ticks, frontend, True, 'watermark', ())
            pending = data['pending']
            if pending is None:
                return None, None, watermark
            target = Target(**pending['target'])
            payload = encode_start(target)
            generation = Generation(**pending['frontend'])
            attempt = pending['attempt']
            game_id = pending['game_id']
            started = pending['started_ns']
            expires = pending['expires_ns']
            preflight = pending['preflight_ns']
            uncertain = pending['uncertain_since']
            ticks = pending['boot_ticks']
            if (not re.fullmatch(r'[0-9a-f]{32}', attempt) or not isinstance(game_id, str)
                    or any(type(n) is not int for n in (started, expires, uncertain, ticks, preflight))
                    or not 0 <= preflight <= started < expires or uncertain < started
                    or not valid_generation(generation, ticks)):
                raise ValueError
            request = Dispatch(attempt, payload, target, generation, expires, preflight, ticks)
            return Pending(game_id, request, started, ticks), uncertain, watermark
        except (KeyError, TypeError, ValueError):
            raise LaunchError(503, 'state-unknown') from None

    def write(self, pending, uncertain, watermark):
        record = None
        if pending is not None:
            request = pending.request
            record = dict(game_id=pending.game_id, attempt=request.attempt,
                          target=asdict(request.target), frontend=asdict(request.frontend),
                          expires_ns=request.expires_ns, preflight_ns=request.preflight_ns,
                          started_ns=pending.started_ns,
                          boot_ticks=pending.boot_ticks, uncertain_since=uncertain)
        data = dict(version=1, pending=record,
                    watermark=dict(sampled_ns=watermark.sampled_ns, boot_ticks=watermark.boot_ticks,
                                   frontend=asdict(watermark.frontend)))
        temp = None
        try:
            with NamedTemporaryFile(mode='w', dir=self.directory, prefix='.launch-', delete=False) as file:
                temp = Path(file.name)
                json.dump(data, file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, self.state)
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

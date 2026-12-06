"""Offline maintenance policy. Consumes observations without probing the cabinet."""
from dataclasses import dataclass

MAX_STATUS_AGE = 5
DEFAULT_IDLE_SECONDS = 300


@dataclass(frozen=True)
class Observation:
    sampled_at: float
    last_activity_at: float
    generation: int
    menu: bool
    launching: bool
    emulator: bool
    demo: bool
    navigating: bool
    scraper_or_update: bool


def maintenance_reason(observation, *, now, idle_seconds=DEFAULT_IDLE_SECONDS,
                       in_window=True, expected_generation=None, contended=False):
    """Return a fail-closed reason, or None for a bounded offline work unit."""
    if (observation is None or any(
            type(value) not in (int, float) or not 0 <= value < 2**53
            for value in (now, observation.sampled_at, observation.last_activity_at, idle_seconds))
            or idle_seconds <= 0 or not 0 <= now - observation.sampled_at <= MAX_STATUS_AGE
            or not 0 <= observation.last_activity_at <= observation.sampled_at
            or type(observation.generation) is not int or observation.generation < 0):
        return 'stale-or-unknown'
    if (expected_generation is not None and (
            type(expected_generation) is not int or observation.generation != expected_generation)):
        return 'activity-generation-changed'
    if observation.menu is not True or any(flag is not False for flag in (
            observation.launching, observation.emulator, observation.demo,
            observation.navigating, observation.scraper_or_update)):
        return 'native-activity-or-unknown'
    if observation.sampled_at - observation.last_activity_at < idle_seconds:
        return 'menu-idle-too-short'
    if in_window is not True:
        return 'outside-maintenance-window'
    if contended is not False:
        return 'resource-contention'
    return None

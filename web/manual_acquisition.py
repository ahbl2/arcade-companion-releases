"""Pure admission check for one serialized, destination-side acquisition."""
from dataclasses import dataclass

from native_documents import enforce_budget, has_headroom


@dataclass(frozen=True)
class Destination:
    identity: str
    mounted: bool
    inventory_complete: bool
    aggregate_bytes: int
    capacity_bytes: int
    available_bytes: int
    local_verified: bool = False


def plan_acquisition(destination, *, expected_identity, idle_confirmed,
                     authorized, partial_limit, additional_working_bytes=0, checking_existing=False):
    """Return the maximum additional bytes reserved, or deny the plan.

    Inputs are fresh operator/provider evidence. The identity must bind the
    approved filesystem volume and native store scope. The aggregate already
    includes existing partials and every in-scope document store. A recheck
    after staging can set checking_existing when no new bytes are reserved.
    """
    if (destination is None or destination.mounted is not True
            or not isinstance(expected_identity, str) or not expected_identity.strip()
            or destination.identity != expected_identity):
        raise ValueError('Approved native destination is not mounted')
    if destination.local_verified is not True:
        raise ValueError('Verified local native volume required')
    if idle_confirmed is not True or authorized is not True:
        raise ValueError('Confirmed idle state and acquisition authorization required')
    if destination.inventory_complete is not True:
        raise ValueError('Complete document inventory required')
    counts = (destination.aggregate_bytes, destination.capacity_bytes,
              destination.available_bytes, partial_limit, additional_working_bytes)
    if (any(type(count) is not int or count < 0 for count in counts)
            or (partial_limit == 0 and checking_existing is not True)
            or destination.available_bytes > destination.capacity_bytes):
        raise ValueError('Invalid storage evidence or staging bound')
    peak = partial_limit + additional_working_bytes
    enforce_budget(destination.aggregate_bytes, peak)
    if not has_headroom(destination.available_bytes, destination.capacity_bytes, peak):
        raise ValueError('Destination would fall below 15% available space')
    return peak

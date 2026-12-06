"""Read-only bridge for complete LCD and web identity snapshots.

The bridge accepts typed GameIdentity schema-v1 records. Serialized records
must first pass GameIdentity.from_dict. Every web record must carry the bridge
generation, including records that have no bearing on the observed target.
"""

from collections.abc import Iterable
import hashlib
import json
from types import MappingProxyType

from .game_identity import GameIdentity, IdentityError, SCHEMA_VERSION

NativeTarget = tuple[str, str]
SUPPORTED_IDENTITY_SCHEMA_VERSION = 1


def _validate_target(target: NativeTarget) -> None:
    GameIdentity.from_native_target("0" * 32, target)
    if target[1].endswith("/"):
        raise IdentityError("native ROM target must name a file")


def _target_set(targets: Iterable[NativeTarget]) -> set[NativeTarget]:
    try:
        iterator = iter(targets)
    except TypeError:
        raise IdentityError("native snapshot must contain target pairs") from None

    unique = set()
    for target in iterator:
        _validate_target(target)
        if target in unique:
            raise IdentityError("duplicate native target")
        unique.add(target)
    return unique


def _generation(targets: set[NativeTarget]) -> str:
    # Versioned serialization: sorted pairs, compact ASCII JSON, domain prefix.
    payload = json.dumps(sorted(targets), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(b"arcade-identity-targets-v1\n" + payload.encode("ascii")).hexdigest()


def target_generation(targets: Iterable[NativeTarget]) -> str:
    """Compute the SHA-256 generation of a complete set of exact targets."""
    return _generation(_target_set(targets))


class IdentityBridge:
    """Validate and copy a matched snapshot pair for in-memory resolution."""

    def __init__(
        self,
        web_records: Iterable[GameIdentity],
        lcd_targets: Iterable[NativeTarget],
    ) -> None:
        if SCHEMA_VERSION != SUPPORTED_IDENTITY_SCHEMA_VERSION:
            raise IdentityError("unsupported identity schema version")

        targets = _target_set(lcd_targets)
        generation = _generation(targets)
        by_target: dict[NativeTarget, str] = {}
        game_ids: set[str] = set()
        try:
            records = iter(web_records)
        except TypeError:
            raise IdentityError("web snapshot must contain identity records") from None

        for record in records:
            if type(record) is not GameIdentity:
                raise IdentityError("web snapshot requires GameIdentity schema-v1 records")
            try:
                record = GameIdentity.from_dict(record.to_dict())
            except AttributeError:
                raise IdentityError("incomplete web identity record") from None
            target = (record.native_system_id, record.native_rom_path)
            _validate_target(target)
            if target in by_target:
                raise IdentityError("duplicate web native target")
            if record.game_id in game_ids:
                raise IdentityError("duplicate web game ID")
            if record.library_generation != generation:
                raise IdentityError("web identity generation is missing or differs from LCD snapshot")
            by_target[target] = record.game_id
            game_ids.add(record.game_id)

        if not by_target:
            raise IdentityError("web snapshot has no generation-bearing records")
        if by_target.keys() != targets:
            raise IdentityError("web and LCD snapshot target sets differ")

        self._generation = generation
        self._by_target = MappingProxyType(by_target)

    def resolve(self, observed_target: NativeTarget, lcd_generation: str) -> str | None:
        """Return only the opaque ID, or None for an exact miss.

        Raise IdentityError for invalid observations or a mismatched generation.
        """
        if not isinstance(lcd_generation, str) or lcd_generation != self._generation:
            raise IdentityError("LCD observation generation differs from bridge snapshot")
        _validate_target(observed_target)
        return self._by_target.get(observed_target)

"""Versioned, read-only identity for one exact native Recalbox game target.

This contract never resolves titles or basenames and performs no filesystem I/O.
Runtime-specific control and cheat evidence belongs in a separate fingerprinted
contract; a game identity alone does not prove mappings or compatibility.
"""
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
from typing import Mapping

SCHEMA_VERSION = 1
_OPAQUE_ID = re.compile(r"^[0-9a-f]{32}$")
_SYSTEM_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_FIELDS = {
    "schema_version",
    "game_id",
    "native_system_id",
    "native_rom_path",
    "library_generation",
}


class IdentityError(ValueError):
    """The identity payload is malformed or ambiguous."""


@dataclass(frozen=True)
class GameIdentity:
    """Opaque web ID bound to an exact native system and ROM path."""

    game_id: str
    native_system_id: str
    native_rom_path: str
    library_generation: str | None = None

    def __post_init__(self):
        _validate(self.game_id, self.native_system_id, self.native_rom_path,
                  self.library_generation)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": SCHEMA_VERSION,
            "game_id": self.game_id,
            "native_system_id": self.native_system_id,
            "native_rom_path": self.native_rom_path,
            "library_generation": self.library_generation,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, object]) -> "GameIdentity":
        if not isinstance(value, Mapping):
            raise IdentityError("identity must be an object")
        if set(value) != _FIELDS:
            raise IdentityError("identity fields do not match schema version 1")
        version = value["schema_version"]
        if type(version) is not int or version != SCHEMA_VERSION:
            raise IdentityError("unsupported identity schema version")
        return cls(
            game_id=value["game_id"],
            native_system_id=value["native_system_id"],
            native_rom_path=value["native_rom_path"],
            library_generation=value["library_generation"],
        )

    @classmethod
    def from_native_target(
        cls,
        game_id: str,
        target: tuple[str, str],
        library_generation: str | None = None,
    ) -> "GameIdentity":
        if not isinstance(target, tuple) or len(target) != 2:
            raise IdentityError("native target must be an exact (system, ROM path) tuple")
        return cls(game_id, target[0], target[1], library_generation)


def _validate(game_id, system_id, rom_path, generation):
    if not isinstance(game_id, str) or not _OPAQUE_ID.fullmatch(game_id):
        raise IdentityError("game_id must be a 32-character lowercase opaque ID")
    if not isinstance(system_id, str) or not _SYSTEM_ID.fullmatch(system_id):
        raise IdentityError("native_system_id is invalid")
    if not isinstance(rom_path, str) or not rom_path or len(rom_path) > 1024:
        raise IdentityError("native_rom_path must be a bounded absolute path")
    if not rom_path.startswith("/") or "\x00" in rom_path or "\\" in rom_path or "//" in rom_path:
        raise IdentityError("native_rom_path must be an unambiguous POSIX absolute path")
    if any(part in (".", "..") for part in rom_path.split("/")[1:]):
        raise IdentityError("native_rom_path cannot contain traversal segments")
    if not PurePosixPath(rom_path).is_absolute():
        raise IdentityError("native_rom_path must be absolute")
    if generation is not None and (
        not isinstance(generation, str) or not _SHA256.fullmatch(generation)
    ):
        raise IdentityError("library_generation must be a SHA-256 digest or null")

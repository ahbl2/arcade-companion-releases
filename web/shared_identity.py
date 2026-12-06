"""Web adapter from the existing private Catalog target map to GameIdentity v1."""
from pathlib import Path
import sys

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from shared.game_identity import GameIdentity


def from_catalog_target(game_id, target, library_generation=None):
    """Convert the catalog's exact tuple without title or basename inference."""
    return GameIdentity.from_native_target(game_id, target, library_generation)

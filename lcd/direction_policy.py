"""Conservative per-game direction policy; decisions never alter emulator input."""
from direction_evidence import native_mode
from foundation import ROOT

ARCADE = frozenset(('fbneo', 'mame', 'neogeo'))


def decide(system, mode, *, identity_verified=False, native_verified=False):
    if system not in ARCADE:
        return 'preserve_console'
    if not identity_verified:
        return 'preserve_unverified'
    if mode in ('eight', 'buttons_only'):
        return 'preserve_original'
    if mode not in ('cardinal4', 'horizontal2', 'vertical2'):
        return 'preserve_special_or_unknown'
    if native_verified and mode == 'cardinal4':
        return 'preserve_native'
    return 'investigate_native_or_filter'


def decide_for_identity(system, path, core_sha, rom_sha, mode, *, identity_verified=False, root=ROOT):
    """Join native direction evidence only by exact path, core and ROM hashes."""
    behavior = native_mode(path, core_sha, rom_sha, root=root)
    return decide(system, mode, identity_verified=identity_verified,
                  native_verified=behavior == 'cardinal4')

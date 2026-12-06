"""Read-only gameplay guidance for exact ROM and core identities."""
import hashlib
import sqlite3
from pathlib import Path
from direction_evidence import IDENTITIES,CORE,MSPACMAN
from direction_policy import decide_for_identity
from runtime_evidence import find
from foundation import ROOT

ARCADE_TIPS = {
    '/recalbox/share/roms/fbneo/dkong.zip': (
        '59d0cb60d85606b7e5aaa337af177357da49a658aff0cb49aa6926c26ddfd9a2',
        'dkong-behavior-b100.json',
        '6d4d5d5a2f00d5427a65d9f7b2aad5e5d84f29599a9ddc0726da3482ad2795a7',
        ('Check the next ladder for barrels before climbing.',
         'Clear nearby hazards with the hammer before advancing.',
         'On the rivet stage, cross every rivet to clear the screen.'),
    ),
    '/recalbox/share/roms/fbneo/frogger.zip': (
        'd512697847d3121d328898b1c1b4a76c2fecc29efae79380aa4ed6b8fbfa6497',
        'frogger-behavior-b100.json',
        'f20506638b8c3b822b627e50aa42209ca2a737fdb49e999734241a680b1ce8c0',
        ('Ride logs and turtles to cross the river.',
         'Leave diving turtles before they submerge.',
         'Fill all five home bays to advance.'),
    ),
}
# These tips describe documented gameplay mechanics. Diagnostic descriptors
# corroborate only the ROM/core identity.
SOURCED_TIPS = {
    '/recalbox/share/roms/fbneo/1943.zip': (
        '28b13b12e16f6cf39e34c56fbf557f56723f8bc5d0e346756072280d2db01f7e',
        # Capcom 1943 arcade instruction manual, "Game Description".
        # https://arcarc.xmission.com/archive/PDF_Arcade_Manuals_and_Schematics/1943_The_Battle_of_Midway_Instruction_Manual.pdf#page=3
        ('In co-op, overlap planes to share energy with your partner.',
         'Shoot POW icons to cycle the weapon before collecting it.',
         'A second player can join while the mission is underway.'),
    ),
    '/recalbox/share/roms/fbneo/bublbobl.zip': (
        '893a5e0db69178adc7db40d99d38fb1aac0a2c152a1dfba2a2a354df83e5b752',
        # Romstar/Taito Bubble Bobble arcade instruction manual, "Game Operation".
        # https://pixelsarcadegames.com/wp-content/uploads/2025/07/Bubble_Bobble_-_1986_-_Taito.pdf#page=7
        ('Jump onto a bubble to reach higher platforms.',
         'Pop fire, lightning or water bubbles near enemies.',
         'Pop trapped enemies and pick up the bonuses they leave.'),
    ),
    '/recalbox/share/roms/fbneo/digdug.zip': (
        '791c6e5ebf0e21a07fb3e9ca6085bd130fe79ea58ea70e4d4f47abeda070d88e',
        # Atari Dig Dug arcade operator's manual, sections 1-10 and 1-11.
        # https://www.mamechannel.it/files_free/arcade_manuals_unpacked/digdugat.pdf#page=20
        ('Lead monsters below a rock, then dig away before it falls.',
         'Drop two rocks to reveal a timed bonus in the center.',
         'Fygar breathes through dirt. Approach from above or below.'),
    ),
    '/recalbox/share/roms/fbneo/galaga.zip': (
        'ee2f28e250c9d3b1b2f7f38887d3df356f6beaa6be94bd4c6f7d12718649320c',
        # Bandai Namco Arcade Game Series: Galaga manual, "How to Play".
        # https://dlassets-ssl.xboxlive.com/public/content/8ae7a101-f001-416a-9aa2-170a1bf54bc2/GameManual/70077373-2459-4ed9-8b2c-4f94ccfe43fc/tr-TR/index.html
        # Namco Ms. Pac-Man/Galaga operator's manual p. 5 covers the attacking boss.
        # https://tamdb.net/download/5286/pdf/5286.pdf#page=5
        ('With a spare ship left, let a boss capture your fighter.',
         'Defeat that boss during its dive to form a dual fighter.',
         'Destroy every alien in the bonus round for a perfect score.'),
    ),
    '/recalbox/share/roms/fbneo/joust.zip': (
        'c6637434fd6877907df6a491a47033b12b510505ab1b27e5d0ddf785f483ebfc',
        # Williams Joust arcade instruction manual, "Game Play".
        # https://www.seanriddle.com/joust.html
        ('Gain altitude before engaging. The higher rider wins.',
         'Collect dropped eggs before another rider hatches.'),
    ),
    '/recalbox/share/roms/fbneo/mslug.zip': (
        '653d7e137dc33673ac43c5d5d293bf86eef1dd524b0896fb8733254633989d3e',
        # Metal Slug Anthology manual, "The Game Screen", pp. 6–7.
        # https://manuals.plus/m/e830fc21956fc8b94c8128e091765e47c87522f7a62965fe036dc6de0dc85886.pdf
        ('Save limited ammo. Your handgun never runs out.',
         'Check tank health on the Slug gauge before a boss.',
         'Check weapon pickups before swapping guns.'),
    ),
}
GUIDED_PATHS = frozenset(IDENTITIES.keys() | ARCADE_TIPS.keys() | SOURCED_TIPS.keys())


def sha(path):
    with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def guidance(c,path,core,*,probe=find,fingerprint=sha,root=ROOT):
    if core!='fbneo' or path not in GUIDED_PATHS:return ()
    try:
        launch=probe(path,core)
        if not launch or launch.rom!=path or launch.core!=core:return ()
        rom=fingerprint(path)
        core_sha=fingerprint('/usr/lib/libretro/fbneo_libretro.so')
        arcade = ARCADE_TIPS.get(path)
        sourced = SOURCED_TIPS.get(path)
        expected_rom = (arcade or sourced or IDENTITIES[path])[0]
        if rom!=expected_rom or core_sha!=CORE:return ()
        if not c.execute("select 1 from game where path=? and active=1 and system='fbneo'",(path,)).fetchone():return ()
        if not c.execute("select 1 from descriptor_capture where path=? and core_sha=? and rom_sha=? and profile='diagnostic_default'",(path,core_sha,rom)).fetchone():return ()
        if arcade:
            _, record, record_sha, tips = arcade
            if sha(Path(root) / 'evidence' / record) != record_sha:
                return ()
        elif sourced:
            tips = sourced[1]
        else:
            if decide_for_identity('fbneo',path,core_sha,rom,'cardinal4',
                                   identity_verified=True,root=root)!='preserve_native':return ()
            # Namco Ms. Pac-Man/Galaga manual, "Hints for Survival", p. 4.
            # https://tamdb.net/download/5286/pdf/5286.pdf#page=4
            if path == MSPACMAN:
                tips = ('Look for a side tunnel when ghosts close in.',
                        'Watch the new maze layout. Tunnel positions change.',
                        'Save a power pellet until nearby ghosts converge.')
            else:
                tips = ('Eat all dots and avoid ghosts.',
                        'Power pellets let you chase ghosts.')
            tips += ('Native 4-way turns verified in P1 core tests.',)
        if probe(path,core)!=launch:return ()
        return tips
    except (OSError,ValueError,sqlite3.Error):return ()


# This exact note is verified independently of the native Tips inventory.
_CONTROL_GUIDANCE = frozenset({'Native 4-way turns verified in P1 core tests.'})
def control_guidance(c, path, core, **kwargs):
    """Return only runtime-verified control notes, never gameplay tips."""
    if path not in IDENTITIES:
        return ()
    return tuple(line for line in guidance(c, path, core, **kwargs)
                 if line in _CONTROL_GUIDANCE)

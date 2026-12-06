"""Evidence-backed native directional behavior, scoped to exact identities."""
import hashlib
import json
from pathlib import Path
from foundation import ROOT
PACMAN='/recalbox/share/roms/fbneo/pacman.zip'
CORE='5c7e50eee8e2701d1fd4166eb5ac3f341137e252112d0cc8270680a8c112d521'
ROM='304187ea341bf701cfb33c5bc169c372719dad2ee0476d0387462e5a5c1882a6'
MSPACMAN='/recalbox/share/roms/fbneo/mspacman.zip'
MSROM='fd0d210a53d97ebd025b47f4ee1b23164aec0dd947d56b0c1984033908894a41'
TRANSITION_LABELS = (
    'boot', 'coin', 'release', 'start', 'ready', 'hold',
    'transition', 'release_old', 'neutral',
)
IDENTITIES={
    PACMAN:(ROM,
            'pacman-behavior-b96.json',
            'e7eaa940bd7a075be87e6027e223905c694987fd052b3c70423db4bd74e52559',
            'pacman-transitions-b97.json',
            '69377caf3b464ccf5efef75b327771167b2b6817f41cbac45a43b813f198edd2'),
    MSPACMAN:(MSROM,
              'mspacman-behavior-b99.json',
              '9e0f43ed963ecb315217c9b56714d5a28425fc4cfc3edb3fc2389c1196aaebe4',
              'mspacman-transitions-b100.json',
              'a33f451ab22e540f7d359c9ce3fdfecda27d3e959c48e435cf4b04e06363a7bb'),
}
def fingerprints(rows):
    return tuple((r['video'],r['ram']) for r in rows)
def validate(static,transitions,rom_sha=ROM):
    try:
        for a in (static,transitions):
            if not all(v['core']['sha256']==CORE and v['rom_sha256']==rom_sha for v in a.values()):return False
        s={k:[r for r in v['observations'] if 'label' in r] for k,v in static.items()}
        refs=('baseline','up','down','left','right')
        if len({fingerprints(s[k][-2:]) for k in refs})!=5:return False
        if len({fingerprints(v[:5]) for v in s.values()})!=1:return False
        for a,b in [('diagonal','up'),('up_right','up'),('down_left','down'),('down_right','down'),('opposite_vertical','baseline'),('opposite_horizontal','baseline')]:
            if fingerprints(s[a][-2:])!=fingerprints(s[b][-2:]):return False
        for pair in ('right:up','up:right','left:down','down:left'):
            v=[transitions[pair+':'+k]['observations'] for k in ('overlap','new','old')]
            if any(tuple(row['label'] for row in observations) != TRANSITION_LABELS
                   for observations in v):
                return False
            if not all(x[:6]==v[0][:6] for x in v):return False
            if fingerprints(v[0][6:])!=fingerprints(v[1][6:]):return False
            if fingerprints(v[0][6:])==fingerprints(v[2][6:]):return False
        return True
    except (KeyError,TypeError,ValueError,IndexError):return False
def native_mode(path,core_sha,rom_sha,*,root=ROOT):
    entry=IDENTITIES.get(path)
    if not entry or core_sha!=CORE or rom_sha!=entry[0]:return None
    try:
        raw_static=(Path(root)/'evidence'/entry[1]).read_bytes()
        raw_transitions=(Path(root)/'evidence'/entry[3]).read_bytes()
        if hashlib.sha256(raw_static).hexdigest()!=entry[2]:return None
        if hashlib.sha256(raw_transitions).hexdigest()!=entry[4]:return None
        a=json.loads(raw_static.decode('utf-8'))
        b=json.loads(raw_transitions.decode('utf-8'))
        return 'cardinal4' if validate(a,b,rom_sha) else None
    except (OSError,UnicodeDecodeError,ValueError):return None

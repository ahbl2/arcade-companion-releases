"""Only useful, evidence-backed guidance; no restatement of control labels."""
import re
from dataclasses import dataclass
from pathlib import Path
from functools import lru_cache
from command_index import read,lookup
ROOT=Path(__file__).resolve().parent
SOURCE_SHA='bd1c65bec661c3a404df70b5a6b2385461babe5c4621308c41753c0f367fe67e'
SOURCE=ROOT/'media'/'command.dat'
PILOTS={ '/recalbox/share/roms/fbneo/mk3.zip':('mk3','Mortal Kombat 3 (Rev 2.0/Rev 2.1)'), '/recalbox/share/roms/fbneo/umk3.zip':('umk3','Ultimate Mortal Kombat 3') }
STAGE_FATALITY_STAGES={
    '/recalbox/share/roms/fbneo/mk3.zip':"Shao Kahn's Tower, The Pit 3, The Subway",
    '/recalbox/share/roms/fbneo/umk3.zip':"Shao Kahn's Tower, The Pit 3, The Subway, Scorpion's Lair",
}
BUTTONS={'^G':'HP','^E':'LP','_G':'Block','^J':'HK','^H':'LK','@R-button':'Run'}
LABELS={'HP':'High Punch','LP':'Low Punch','Block':'Block','HK':'High Kick','LK':'Low Kick','Run':'Run'}
DIRECTIONS={'_1':'↙','_2':'↓','_3':'↘','_4':'←','_6':'→','_7':'↖','_8':'↑','_9':'↗'}
SF2CE='/recalbox/share/roms/fbneo/sf2ce.zip'
SF2CE_ACTIONS=('Weak Punch','Medium Punch','Strong Punch','Weak Kick','Medium Kick','Strong Kick')
SF2CE_BUTTONS={'^E':'Weak Punch','^F':'Medium Punch','^G':'Strong Punch',
               '^H':'Weak Kick','^I':'Medium Kick','^J':'Strong Kick',
               '_P':'Any Punch','_K':'Any Kick'}
GAME_SOURCES={
    '/recalbox/share/roms/fbneo/mk3.zip':{
        'alias':'mk3','title':'Mortal Kombat 3 (Rev 2.0/Rev 2.1)',
        'buttons':BUTTONS,'actions':tuple(LABELS.values()),
        'legend':{token:LABELS[label] for token,label in BUTTONS.items()},
    },
    '/recalbox/share/roms/fbneo/umk3.zip':{
        'alias':'umk3','title':'Ultimate Mortal Kombat 3',
        'buttons':BUTTONS,'actions':tuple(LABELS.values()),
        'legend':{token:LABELS[label] for token,label in BUTTONS.items()},
    },
    SF2CE:{
        'alias':'sf2ce','title':"Street Fighter II': Champion Edition",
        'buttons':SF2CE_BUTTONS,'actions':SF2CE_ACTIONS,
        'legend':{token:label for token,label in SF2CE_BUTTONS.items() if token.startswith('^')},
        'legend_suffix':{'^E':'_P','^F':'_P','^G':'_P','^H':'_K','^I':'_K','^J':'_K'},
    },
}
@dataclass(frozen=True)
class Move:
    character:str
    name:str
    sequence:str
    kind:str
    line:int

def translate(raw,buttons=None):
    # Accept simple motions and explicit simultaneous presses. Unsupported
    # charge/condition syntax stays hidden rather than being approximated.
    buttons=BUTTONS if buttons is None else buttons
    timing=re.fullmatch(r'_O(\^G|\^E|_G|\^J|\^H|@R-button) for ([1-9][0-9]?) seconds?',raw)
    if timing and timing[1] in buttons:return 'Hold '+buttons[timing[1]]+' '+timing[2]+'s, release'
    token_re=re.compile('|'.join(re.escape(t) for t in
                                 sorted((*buttons,*DIRECTIONS,'_+'),key=len,reverse=True)))
    result=[];pos=0;join=False
    while pos<len(raw):
        if raw[pos].isspace():pos+=1;continue
        m=token_re.match(raw,pos)
        if not m:return None
        token=m.group();pos=m.end()
        if token=='_+':
            if not result or join:return None
            join=True;continue
        label=buttons.get(token,DIRECTIONS.get(token))
        if join:result[-1]+=' + '+label;join=False
        else:result.append(label)
    if join or not result:return None
    return '  '.join(result)

@lru_cache(maxsize=2)
def indexed(source,size,mtime):
    digest,index=read(source)
    return index if digest==SOURCE_SHA else {}

def moves(path,panel,source=None):
    spec=GAME_SOURCES.get(path)
    if not spec:return ()
    if any(sum(v.status=='verified' and v.action==label for v in panel.values())!=1
           for label in spec['actions']):return ()
    try:
        source=Path(source or SOURCE);st=source.stat()
        if st.st_size>8_000_000:return ()
        entry=lookup(indexed(source,st.st_size,st.st_mtime_ns),spec['alias'])
        if not entry or not entry.lines[0].startswith(spec['title']):return ()
        # Pin each driver's button legend; physical panel assignments are
        # independently verified by the mapping provider before display.
        for token,label in spec['legend'].items():
            suffix=spec.get('legend_suffix',{}).get(token)
            ending=r'\s+\('+re.escape(suffix)+r'\)' if suffix else r'(?:\s+\([^)]*\))?'
            if not any(re.fullmatch(re.escape(token)+r'\s*:\s*'+re.escape(label)+ending,x.strip())
                       for x in entry.lines):return ()
        character='';result=[];section='special'
        for n,line in enumerate(entry.lines,entry.source_line+2):
            h=re.fullmatch(r'- ([A-Z][A-Z -]+) -',line.strip())
            if h:
                character=h[1];section='special'
                if character in ('CONTROLS','HOW TO PLAY','COMMON COMMANDS','SECRET CHARACTERS','CHEATS'):character=''
                continue
            if not character:continue
            if line.strip()=='Finishing Moves':section='fatality';continue
            if line.strip()=='Kombos':section='combo';continue
            m=re.fullmatch(r'_@ ([^\s].*?)\s{2,}(\S.*)',line)
            if m and section=='special':
                seq=translate(m[2],spec['buttons']);name=m[1].strip()
                if seq and len(name)<=35 and len(seq)<=55:result.append(Move(character,name,seq,'special',n))
            if section=='fatality':
                f=re.fullmatch(r'- (Fatality [12])\s{2,}\((close|sweep|full screen|anywhere|jump)\) (.+)',line)
                if f:
                    seq=translate(f[3],spec['buttons'])
                    if seq and len(seq)<=55:result.append(Move(character,f[1]+' • '+f[2],seq,'fatality',n))
                stage=re.fullmatch(r'- Stage Fatality\s{2,}(\S.*)',line)
                if stage:
                    seq=translate(stage[1],spec['buttons'])
                    if seq and len(seq)<=55:result.append(Move(character,'Stage Fatality • close',seq,'stage_fatality',n))
            if section=='combo':
                combo=re.fullmatch(r'([2-9]|[1-9][0-9])-hits? \(([1-9][0-9]?|100)%\):\s*(.+)',line.strip())
                if combo:
                    seq=translate(combo[3],spec['buttons'])
                    if seq and len(seq)<=55:
                        result.append(Move(character,f'{combo[1]} hits • {combo[2]}% damage',seq,'combo',n))
        return tuple(result)
    except (OSError,ValueError,UnicodeError):return ()

def command_pages(path,panel,source=None,*,character=None):
    # Round-robin character coverage before second pages and finishers.
    # Character selection is explicit, never inferred from gameplay inputs.
    groups={}
    for move in moves(path,panel,source):
        if character is not None and move.character!=character:continue
        groups.setdefault((move.kind,move.character),[]).append(move)
    result=[]
    for kind,suffix in (('special',''),('combo',' • COMBOS'),('fatality',' • FINISHERS'),
                        ('stage_fatality',' • STAGE FATALITY')):
        pages=[[(name+suffix,tuple(f'{m.name}   |   {m.sequence}' for m in rows[i:i+3])) for i in range(0,len(rows),3)] for (k,name),rows in groups.items() if k==kind]
        for i in range(max(map(len,pages),default=0)):
            result.extend(group[i] for group in pages if i<len(group))
    return tuple(result)

def fallback(scope):
    return ('Move guide unavailable for this configuration.',)

"""Local user-supplied command.dat indexing, not a redistribution of its contents.
Exact aliases only; retain raw notation and provenance, never infer physical inputs."""
from dataclasses import dataclass
from pathlib import Path
import hashlib,re
@dataclass(frozen=True)
class Entry:
    aliases:tuple
    lines:tuple
    source_line:int
def parse(raw):
    aliases=(); lines=[]; start=0; active=False; entries=[]
    for n,line in enumerate(raw.splitlines(),1):
        line=line.strip('\ufeff')
        if line.startswith('$info='):
            aliases=tuple(dict.fromkeys(x.strip() for x in line[6:].split(',') if re.fullmatch(r'[a-zA-Z0-9_]+',x.strip())))
            lines=[];active=False;start=n
        elif line=='$cmd':
            active=bool(aliases)
        elif line=='$end':
            if active and lines:entries.append(Entry(aliases,tuple(lines),start))
            aliases=();lines=[];active=False
        elif active and not line.startswith('#'):
            lines.append(line)
    index={}
    for entry in entries:
        for alias in entry.aliases:index.setdefault(alias,[]).append(entry)
    return index
def lookup(index,alias):
    matches=index.get(alias,[])
    return matches[0] if len(matches)==1 else None
def read(path):
    raw=Path(path).read_bytes()
    return hashlib.sha256(raw).hexdigest(),parse(raw.decode('utf-8-sig'))
def pages(lines,limit=4):
    if limit<1:raise ValueError('Invalid page size')
    rows=[x.strip() for x in lines if x.strip() and not all(c in '─═-' for c in x.strip())]
    return tuple(tuple(rows[i:i+limit]) for i in range(0,len(rows),limit))

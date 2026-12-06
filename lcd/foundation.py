"""Display-independent prototype; no live hardware writes."""
from dataclasses import dataclass
from pathlib import Path
import json, sqlite3, hashlib
from PIL import Image, ImageDraw, ImageFont
ROOT=Path(__file__).resolve().parent
AUDIT=ROOT.parent/'recalbox-audit'/'ultimate-arcade'/'evidence'
SCHEMA="""
CREATE TABLE IF NOT EXISTS game(path TEXT PRIMARY KEY, system TEXT NOT NULL, title TEXT NOT NULL, players INTEGER, active INTEGER NOT NULL DEFAULT 1, metadata TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS assertion(path TEXT NOT NULL REFERENCES game(path), core TEXT NOT NULL, player INTEGER NOT NULL, slot TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('verified','reported','default','inferred','unknown','unused')), source TEXT NOT NULL, priority INTEGER NOT NULL, PRIMARY KEY(path,core,player,slot,source));
CREATE TABLE IF NOT EXISTS calibration(player INTEGER, slot TEXT, usb_path TEXT, input_id TEXT, color TEXT, x INTEGER, y INTEGER, verified INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(player,slot));
CREATE TABLE IF NOT EXISTS original_input(path TEXT, core TEXT, input_id TEXT, action TEXT, source TEXT, status TEXT, PRIMARY KEY(path,core,input_id,source));
CREATE TABLE IF NOT EXISTS identity_evidence(path TEXT, source TEXT, payload TEXT, PRIMARY KEY(path,source));
CREATE TABLE IF NOT EXISTS instruction(path TEXT, core TEXT, kind TEXT, text TEXT, source TEXT, status TEXT, PRIMARY KEY(path,core,kind,source));
"""
def connect(path):
    c=sqlite3.connect(path); c.execute('PRAGMA foreign_keys=ON'); c.executescript(SCHEMA); return c
def import_inventory(c, rows):
    paths=[r['path'] for r in rows]
    if not paths or len(set(paths))!=len(paths): raise ValueError('empty or duplicate snapshot')
    with c:
        c.execute('UPDATE game SET active=0')
        c.executemany('INSERT INTO game(path,system,title,players,metadata) VALUES(?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET system=excluded.system,title=excluded.title,players=excluded.players,metadata=excluded.metadata,active=1',[(r['path'],r['system'],r['name'],r.get('players'),json.dumps(r,ensure_ascii=False)) for r in rows])
    return hashlib.sha256('\n'.join(sorted(paths)).encode()).hexdigest()
def resolve(c,path,core,player,slot):
    rows=c.execute('SELECT action,status,priority,core FROM assertion WHERE path=? AND core IN (?,?) AND player=? AND slot=? ORDER BY (core=?) DESC,priority DESC',(path,core,'*',player,slot,core)).fetchall()
    if not rows: return ('Unknown','unknown')
    rank=rows[0][2:]
    best={(r[0],r[1]) for r in rows if r[2:]==rank}
    return next(iter(best)) if len(best)==1 else ('Conflicting evidence','unknown')
@dataclass
class State:
    mode:str='idle'
    path:str=''
    session:str=''
    def event(self,kind,path='',session=''):
        if kind=='launch' and path and session: self.mode,self.path,self.session='play',path,session
        elif kind=='exit' and self.mode=='play' and session==self.session: self.mode,self.path,self.session='browse',self.path,''
        elif kind=='browse' and self.mode!='play': self.mode,self.path='browse',path
        elif kind=='idle' and self.mode!='play': self.mode,self.path='idle',''
def render(title,mode,actions,layout=1):
    im=Image.new('RGB',(1920,400),'#101820'); d=ImageDraw.Draw(im)
    def label(x,y,s,size,width,color='#f2f5fa'):
        try: font=ImageFont.truetype('DejaVuSans.ttf',size)
        except OSError:
            try: font=ImageFont.truetype('/usr/share/fonts/truetype/DejaVuSansCondensed.ttf',size)
            except OSError: font=ImageFont.load_default(size=size)
        while d.textlength(s,font=font)>width and len(s)>1: s=s[:-2]+'…' if len(s)>2 else '…'
        d.text((x,y),s,font=font,fill=color)
    label(28,18,title,52,1800)
    label(30,85,mode.upper()+'  |  UNCALIBRATED SIMULATOR',24,1800,'#9ab5c6')
    label(30,138,'Joystick',36,330)
    d.line((150,205,150,300),fill='#9ab5c6',width=15); d.ellipse((120,175,180,235),fill='#9ab5c6')
    label(30,320,'Function unknown',24,330)
    for i in range(6):
        x=390+(i%3)*490 if layout==1 else 390+i*250
        y=132+(i//3)*100 if layout==1 else 165
        action,status=actions.get(str(i+1),('Unknown','unknown'))
        color='#53606b' if status=='unused' else '#d0a95a' if status=='unknown' else '#62c8d6'
        d.ellipse((x,y,x+72,y+72),outline=color,width=5)
        label(x+24,y+14,str(i+1),32,45,color)
        label(x+87,y+12,action,28,390 if layout==1 else 155,color)
    label(390,348,'START / SELECT: functions not verified  •  Numbered slots are placeholders, not cabinet positions',24,1500,'#9ab5c6')
    return im
def main():
    rows=json.loads((AUDIT/'approved-v43-post-api-inventory.json').read_text())
    expected=json.loads((AUDIT/'FINAL_PROJECT_SUMMARY.json').read_text())
    assert len(rows)==expected['remaining_inventory']
    digest=hashlib.sha256('\n'.join(sorted(r['path'] for r in rows)).encode()).hexdigest()
    assert digest==expected['inventory_sha256'],digest
    c=connect(ROOT/'controls.sqlite'); import_inventory(c,rows)
    for layout in (1,2):
        render('Arcade Control Assistant','browse',{},layout).save(ROOT/'previews'/f'layout-{layout}.png')
    print('Imported',len(rows),'paths; fingerprint',digest,'integrity',c.execute('PRAGMA integrity_check').fetchone()[0])
if __name__=='__main__': main()


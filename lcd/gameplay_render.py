"""Editable geometry and persistent control panel, inspired by CPWizard's layout model.
Photo-derived positions only; no upstream graphics copied."""
import json
from pathlib import Path
from PIL import Image,ImageDraw
from browse_render import text,font
from layout_policy import Input,SLOTS,choose
from verified_guidance import guidance, control_guidance
from runtime_mapping import resolve as verified_mapping
from content_policy import command_pages,fallback,GAME_SOURCES,STAGE_FATALITY_STAGES
from native_documents import lookup_documents_for_game
ROOT=Path(__file__).resolve().parent
TITLE_ANCHOR = (24, 4)
TITLE_SIZE = 34
HEADER_RULE_Y = 46
PANEL_TOP = 48
PANEL_DIVIDER_X = 955

def fighter_name(label):
    return label.removesuffix(' • FINISHERS').removesuffix(' • COMBOS').removesuffix(' • STAGE FATALITY')

def geometry():
    return json.loads((ROOT/'panel_geometry.json').read_text())
def panel(d,x,player,inputs,g,shared=False,unresolved=False):
    color=g['player_colors'][str(player)]
    if shared:
        d.ellipse((x+24,59,x+38,73),fill=g['player_colors']['1'])
        d.ellipse((x+44,59,x+58,73),fill=g['player_colors']['2'])
        text(d,(x+70,51),'SHARED P1 / P2',24,450,'#ccd6e0')
        color='#cda761'
    else:
        text(d,(x+24,51),'MAPPING UNVERIFIED' if unresolved else f'PLAYER {player}',24,880,color)
    for slot,(cx,cy) in g['slots'].items():
        a=inputs.get(slot,Input('Unknown','unknown'))
        status=a.status if a.status in ('verified','unused') else 'unknown'
        label=a.action if status=='verified' else 'Unused' if status=='unused' else '?'
        cx+=x
        if slot=='joystick':
            d.ellipse((cx-40,cy-40,cx+40,cy+40),fill='#263443',outline=color,width=3)
            d.line((cx,cy,cx,cy-32),fill='#b8c8d6',width=10)
            d.ellipse((cx-21,cy-53,cx+21,cy-11),fill=color)
            text(d,(cx-75,cy+48),label,24,165)
        elif slot in ('start','select'):
            d.ellipse((cx-12,cy-12,cx+12,cy+12),outline=color,width=3)
            text(d,(cx+20,cy-14),label,23,165)
        else:
            shade='#46515c' if status=='unused' else color
            d.ellipse((cx-34,cy-34,cx+34,cy+34),fill='#0d1620')
            d.ellipse((cx-29,cy-29,cx+29,cy+29),fill='#263443',outline=shade,width=4)
            d.arc((cx-21,cy-21,cx+21,cy+21),210,330,fill='#8292a2',width=2)
            text(d,(cx-90,cy+32),label,25,190,'#82909c' if status=='unused' else '#edf5ff')

def render_game(title,players,p1,p2,*,identity_verified=False,commands=(),tips=(),
                info=(),g=None,page=0,native_guidance=(),native_route="",move_pages=(),verification="",
                stage_fatality_stages="",text_observer=None):
    return _render_game("",title,players,p1,p2,identity_verified=identity_verified,
                        commands=commands,tips=tips,info=info,g=g,page=page,
                        native_guidance=native_guidance,native_route=native_route,move_pages=move_pages,
                        verification=verification,stage_fatality_stages=stage_fatality_stages,
                        text_observer=text_observer)

def _render_game(source_title,/,title,players,p1,p2,*,identity_verified=False,commands=(),tips=(),info=(),g=None,page=0,native_guidance=(),native_route="",move_pages=(),verification="",stage_fatality_stages="",text_observer=None):
    g=g or geometry()
    mode=choose(players,p1,p2,identity_verified=identity_verified,commands_verified=bool(commands or move_pages),tips_verified=bool(tips))
    im=Image.new('RGB',(1920,400),'black');d=ImageDraw.Draw(im)
    if text_observer is not None:
        d.text_observer = text_observer
    text(d,TITLE_ANCHOR,title,TITLE_SIZE,1850)
    d.rounded_rectangle((12,PANEL_TOP,943,350),radius=18,fill='#192634',outline='#405367',width=2)
    d.rounded_rectangle((969,PANEL_TOP,1907,350),radius=18,fill='#192634',outline='#405367',width=2)
    d.line((20,HEADER_RULE_Y,1900,HEADER_RULE_Y),fill='#405367',width=2)
    d.line((PANEL_DIVIDER_X,55,PANEL_DIVIDER_X,355),fill='#405367',width=2)
    panel(d,20,1,{} if mode=='fallback' else p1,g,mode.startswith('shared'),unresolved=mode=='fallback')
    if mode=='dual':
        panel(d,980,2,p2,g)
    else:
        header=('HOW TO PLAY' if native_guidance or native_route else 'CONTROLS NOT VERIFIED') if mode=='fallback' else 'SPECIAL MOVES' if mode=='shared_moves' else 'HOW TO PLAY' if tips else 'GAME INFORMATION'
        if not (move_pages and mode=='shared_moves'):
            text(d,(985,57),header,30,900,'#76c6e5')
        lines=(native_guidance or ('Button assignments are not yet verified.','Use the game’s own control instructions.',*info)) if mode=='fallback' else commands if mode=='shared_moves' else tips or info or ('No verified instructions available',)
        if move_pages and mode=='shared_moves':
            character,rows=move_pages[page%len(move_pages)]
            d.rectangle((980,50,1720,100),fill='#192634')
            heading=character if fighter_name(character)!=character else character+' • SPECIAL MOVES'
            text(d,(985,57),heading,30,735,'#e4a64c')
            if source_title:
                text(d,(985,89),f'Pinned command.dat • {source_title}',14,900,'#a1b4c5')
            lines=rows
        count=len(move_pages) if move_pages and mode=='shared_moves' else max(1,(len(lines)+3)//4) if mode!='fallback' else 1
        page=page%count
        if count>1:text(d,(1735,60),f'{page+1} / {count}',23,150,'#a1b4c5')
        if move_pages and mode=='shared_moves':
            for i,line in enumerate(lines):
                name,sequence=line.split('   |   ',1)
                y=105+i*67
                d.rounded_rectangle((985,y,1890,y+60),radius=8,fill='#111c29',outline='#334656')
                text(d,(1000,y+4),name,22,860,'#b9c8d6')
                text(d,(1000,y+27),sequence,28,860,'#f4dfac')
            if character.endswith(' • STAGE FATALITY'):
                text(d,(985,302),'After match win • facing right • + = together',20,900,'#a1b4c5')
                text(d,(985,325),f'Only on {stage_fatality_stages}',20,900,'#a1b4c5')
            else:
                text(d,(985,320),'After match win • facing right • + = together' if character.endswith(' • FINISHERS') else 'Facing right • + = together • HP/LP: punches • HK/LK: kicks',20,900,'#a1b4c5')
            if native_route:
                text(d,(985,365),native_route,16,900,'#8fa4b5')
        else:
            for i,line in enumerate(lines[page*4:page*4+4]):
                text(d,(985,108+i*53),line,29,900)
            if native_route and mode!='shared_moves':
                text(d,(985,320),native_route,17,900,'#8fa4b5')
    if native_route and mode=='dual':
        text(d,(985,365),native_route,16,900,'#8fa4b5')
    text(d,(24,365),verification or ('? = unverified • geometry approximate' if identity_verified else 'Mapping unverified • geometry approximate'),22,1870,'#a1b4c5')
    return im,mode
class LazyPages:
    """Immutable page specification with a single rendered-frame cache."""
    def __init__(self,title,players,p1,p2,**kwargs):
        self.args=(title,players,dict(p1),dict(p2));self.kwargs=dict(kwargs)
        self.kwargs['g']=kwargs.get('g') or geometry()
        mode=choose(players,p1,p2,identity_verified=kwargs.get('identity_verified',False),commands_verified=bool(kwargs.get('commands') or kwargs.get('move_pages')),tips_verified=bool(kwargs.get('tips')))
        lines=kwargs.get('commands',()) if mode=='shared_moves' else kwargs.get('tips',()) or kwargs.get('info',())
        self.count=1 if mode in ('fallback','dual') else len(kwargs['move_pages']) if mode=='shared_moves' and kwargs.get('move_pages') else max(1,(len(lines)+3)//4)
        self._source_title=""
        self._index=None;self._frame=None
    def __len__(self):return self.count
    def __getitem__(self,index):
        if not 0<=index<self.count:raise IndexError(index)
        if index!=self._index:
            if self._source_title:
                self._frame=_render_game(self._source_title,*self.args,page=index,**self.kwargs)[0]
            else:
                self._frame=render_game(*self.args,page=index,**self.kwargs)[0]
            self._index=index
        return self._frame
    def same_spec(self,other):
        return isinstance(other,LazyPages) and self.args==other.args and self.kwargs==other.kwargs and self.count==other.count and self._source_title==other._source_title

    @property
    def characters(self):
        mode=choose(self.args[1],self.args[2],self.args[3],
                    identity_verified=self.kwargs.get('identity_verified',False),
                    commands_verified=bool(self.kwargs.get('move_pages')))
        if mode!='shared_moves':
            return ()
        return tuple(dict.fromkeys(fighter_name(label) for label,_ in self.kwargs['move_pages']))

    def for_character(self,character):
        if character not in self.characters:
            return None
        pages=tuple(page for page in self.kwargs['move_pages']
                    if fighter_name(page[0])==character)
        result=LazyPages(*self.args,**(self.kwargs | {'move_pages':pages}))
        result._source_title=self._source_title
        return result

    def drop_frame(self):
        self._index=self._frame=None

def from_db(c,path,core,*,guidance_provider=guidance):
    return pages_from_db(c,path,core,guidance_provider=guidance_provider)[0]

def page_frames(title,players,p1,p2,**kwargs):
    """Yield only distinct right-side pages for an immutable verified layout."""
    first,mode=render_game(title,players,p1,p2,**kwargs)
    yield first
    if mode in ('fallback','dual'):return
    lines=kwargs.get('commands',()) if mode=='shared_moves' else kwargs.get('tips',()) or kwargs.get('info',())
    for page in range(1,len(kwargs['move_pages']) if kwargs.get('move_pages') and mode=='shared_moves' else (len(lines)+3)//4):
        yield render_game(title,players,p1,p2,page=page,**kwargs)[0]

def pages_from_db(c,path,core,*,guidance_provider=guidance,control_guidance_provider=control_guidance,mapping_provider=verified_mapping,commands_provider=command_pages,command_source=None,text_observer=None,native_lookup_provider=None):
    row=c.execute('select title,players,system from game where path=? and active=1',(path,)).fetchone()
    title,players,system=row or ('Game not indexed',None,'')
    native_root=('/recalbox/share_init/roms'
                 if str(path).startswith('/recalbox/share_init/roms/')
                 else '/recalbox/share/roms')
    native_lookup_provider=native_lookup_provider or lookup_documents_for_game
    native_lookup=native_lookup_provider(path,rom_root=native_root)
    native_docs=native_lookup.documents
    native_kinds={document.kind for document in native_docs}
    native_route='' if not native_kinds else (
        'Native '+', '.join(
            label for kind,label in (('manual','Manual'),('map','Map'),('tips','Tips'))
            if kind in native_kinds
        )+' • Open from game list: START > SHOW MANUAL/MAP.'
    )
    mapping=mapping_provider(c,path,core)
    if mapping:
        p1,p2,scope=mapping
        if commands_provider is command_pages:
            pages=command_pages(path,p1,command_source)
        else:
            pages=commands_provider(path,p1)
        tips=()
        if (not pages and native_lookup.known and native_lookup.coverage_complete
                and 'tips' not in native_lookup.referenced_kinds):
            tips=guidance_provider(c,path,core)
        info=(native_route,) if pages and native_route else () if pages or tips else fallback(scope)
        frames=LazyPages(title,2,p1,p2,identity_verified=True,move_pages=pages,tips=tips,info=info,native_route=native_route,verification=scope,stage_fatality_stages=STAGE_FATALITY_STAGES.get(path,''),text_observer=text_observer)
        if pages and commands_provider is command_pages and path in GAME_SOURCES:
            frames._source_title=GAME_SOURCES[path]['title']
        return frames
    native_tips_gap=(native_lookup.known and native_lookup.coverage_complete
                     and 'tips' not in native_lookup.referenced_kinds)
    if native_tips_gap:
        supplemental=guidance_provider(c,path,core)
    elif guidance_provider is guidance:
        # The verified control note is not a supplemental tip and remains
        # available even when native Tips coverage is unknown or incomplete.
        supplemental=control_guidance_provider(c,path,core)
    else:
        supplemental=()
    return (render_game(title,players,{}, {},info=(system,),native_guidance=supplemental,
                        native_route=native_route,text_observer=text_observer)[0],)

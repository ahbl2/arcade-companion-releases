"""Event-driven guide generation, with retryable output and exact identity."""
from dataclasses import replace
from foundation import State
from events import Event
from browse_render import ROM_ROOTS, render_browse
from native_documents import saved_favorites
from native_theme import theme_system_id
from gameplay_render import pages_from_db,LazyPages
from verified_guidance import GUIDED_PATHS
from runtime_mapping import GAMES
from PIL import ImageChops
from foundation import ROOT
from uuid import uuid4
from time import monotonic
def page_sequence(value):
    return value if isinstance(value,LazyPages) else tuple(value)
def changed(a,b):
    if isinstance(a,LazyPages) or isinstance(b,LazyPages):
        return not (isinstance(a,LazyPages) and a.same_spec(b))
    return len(a)!=len(b) or any(x.size!=y.size or x.mode!=y.mode or ImageChops.difference(x,y).getbbox() is not None for x,y in zip(a,b))
class Service:
    def __init__(self,db,display,clock=monotonic,game_pages=pages_from_db,page_seconds=12,launch_retry=(1,2,4,8), *, theme_root=None, theme_region='', theme_cache=None, all_games_art=None, browse_qr=None):
        self.db=db;self.display=display;self.state=State();self.core='';self.last=None;self.pending=None;self.connected=False;self.system='';self.system_name=''
        self.theme_root = theme_root
        self.theme_region = theme_region
        self.theme_cache = theme_cache
        self.all_games_art = all_games_art
        self.browse_qr = browse_qr
        self.qr_visible = False
        self.rendered_event = None
        self.favorites = None
        self.menu_event = None
        self.launch_event = None
        self.awaiting_menu = False
        self.rendered_menu_history = False
        if page_seconds<=0:raise ValueError("Invalid page interval")
        self.game_pages=game_pages;self.page_seconds=page_seconds;self.pages=();self.page_index=0;self.page_at=None
        self.guide_pages=();self.character=None
        self.launch_retry=tuple(launch_retry);self.refresh_at=[]
        if any(t<=0 for t in self.launch_retry):raise ValueError("Invalid launch retry")
        self.clock=clock;self.retry_at=0;self.failures=0;self.last_error=None;self.current=None;self.probe_at=0
        self.display_override=None;self.override_sent=False;self.release_override_after_send=False;self.release_fallback=None;self.state_revision=0
    def remember_menu(self, event):
        if self.state.mode != 'play':
            self.menu_event = event

    def refresh_favorites(self):
        if self.state.mode == 'system' and theme_system_id(self.system) == 'favorites':
            favorites = saved_favorites(ROM_ROOTS)
            if favorites != self.favorites:
                self.favorites = favorites
                self.pending = self.current = self._render_menu(self.rendered_event)
                self.state_revision += 1
                self.flush(force=False)

    def _render_menu(self, event):
        return render_browse(
            self.db, self.state.mode, self.state.path, self.system, self.system_name,
            ROOT / 'media', event.image, event.box, native=event, theme_root=self.theme_root,
            theme_region=self.theme_region, theme_cache=self.theme_cache,
            all_games_art=self.all_games_art, favorites=self.favorites,
            qr=self.browse_qr if self.qr_visible else None, menu_history=self.rendered_menu_history)

    def suspend_qr(self):
        if not self.qr_visible:
            return
        self.qr_visible = False
        self.last = None
        self.pending = self.current = self._render_menu(self.rendered_event)
        self.state_revision += 1
        self.flush(force=False)

    def exit_menu(self, event):
        menu = self.menu_event
        if menu and menu.kind == 'browse' and menu.path == event.path:
            return menu
        return None

    def accept(self,event,*,new_process=False,confirmed_browse=True,menu_history=False,return_menu=None):
        if event is None:return False
        if event.kind in ('clip', 'clip_exit', 'wake', 'idle') and self.state.mode == 'play':
            return False
        woke = event.kind == 'wake'
        restoring_menu = woke or event.kind == 'clip_exit'
        returning_from_game = event.kind == 'exit'
        if restoring_menu:
            self.awaiting_menu = True
            event = self.menu_event or Event('browse')
        elif event.kind in ('browse', 'system') and self.state.mode != 'play':
            self.remember_menu(event)
            self.awaiting_menu = False
        old=(self.state.mode,self.state.path,self.core,self.system,self.system_name)
        old_session=self.state.session
        if event.kind=='welcome':
            self.state=State();self.core=''
            self.launch_event = None
            self.menu_event = None
            self.awaiting_menu = False
        elif event.kind=='launch':
            self.awaiting_menu = False
            if new_process or self.state.mode!='play' or self.state.path!=event.path or self.core!=event.core:
                self.state.event('launch',event.path,uuid4().hex)
            self.core=event.core
            self.launch_event = event
        elif event.kind=='exit':
            if self.state.mode=='play' and event.path==self.state.path:
                self.state.event('exit',session=self.state.session)
                self.awaiting_menu = True
                launch, self.launch_event = self.launch_event, None
                self.menu_event = return_menu or self.exit_menu(event)
                if self.menu_event:
                    event = self.menu_event
                elif (launch and launch.path == '/recalbox/share/roms/fbneo/sf2.zip'
                      and launch.emulator == 'libretro' and launch.core == 'fbneo'):
                    # RC2 owner photo witnessed this exact native return.
                    # Keep the launch-derived frame out of native menu receipts.
                    event = replace(launch, kind='browse', system='fbneo', system_name='FBNeo')
                    menu_history = True
                else:
                    event = Event('browse')
                self.state.mode, self.state.path = event.kind, event.path
                self.core = ''
            else:
                return False
        elif event.kind=='browse':
            self.state.event('browse',event.path)
            if self.state.mode!='play':self.core=event.core
        elif event.kind=='system':
            if self.state.mode!='play':
                self.state.mode='system';self.state.path='';self.core=''
        elif event.kind=='clip':
            self.state.mode='clip';self.state.path=event.path;self.core=event.core
        elif event.kind=='idle':
            self.state.event('idle')
            self.awaiting_menu = True
            if self.state.mode=='idle':self.core=''
        if self.state.mode!='play' or event.kind=='launch':
            self.system=event.system;self.system_name=event.system_name
        new=(self.state.mode,self.state.path,self.core,self.system,self.system_name)
        qr_visible = bool(self.browse_qr and confirmed_browse and not returning_from_game
                          and (not restoring_menu or woke) and event.kind == self.state.mode
                          and (woke or event.kind == 'browse'
                               or (event.kind == 'clip' and event.path)
                               or (event.kind == 'system' and event.system)))
        qr_changed = qr_visible != self.qr_visible
        self.qr_visible = qr_visible
        self.rendered_menu_history = menu_history and self.state.mode == 'browse' and bool(event.path)
        signature = ((new, event, self.rendered_menu_history)
                     if self.state.mode in ('browse', 'system', 'clip') else (new, None))
        if old==new and old_session==self.state.session and self.last == signature and not qr_changed:return False
        self.state_revision+=1
        # Physical assignments are intentionally withheld until calibration and mapping are verified.
        if self.state.mode!='play' or old_session!=self.state.session:self.character=None
        self.guide_pages=page_sequence(self.game_pages(self.db,self.state.path,self.core)) if self.state.mode=='play' else ()
        self.pages=self._visible_pages()
        self.page_index=0;self.page_at=None
        self.refresh_at=[self.clock()+t for t in sorted(set(self.launch_retry))] if self.state.mode=='play' and self.core=='fbneo' and (self.state.path in GUIDED_PATHS or self.state.path in GAMES) else []
        if self.state.mode == 'system' and theme_system_id(self.system) == 'favorites':
            self.favorites = saved_favorites(ROM_ROOTS)
        self.rendered_event = event
        self.pending = self.pages[0] if self.pages else self._render_menu(event)
        self.last=signature;self.current=self.pending
        if self.state.mode not in ('browse','system') and self.display_override is not None:
            return self.release_display_override()
        return self.flush(force=False)

    def _visible_pages(self):
        if self.character is not None:
            selected=self.guide_pages.for_character(self.character) if isinstance(self.guide_pages,LazyPages) else None
            if selected is not None:
                self.guide_pages.drop_frame()
                return selected
            self.character=None
        return self.guide_pages

    def character_options(self):
        if self.state.mode!='play' or not isinstance(self.guide_pages,LazyPages):
            return None,()
        characters=self.guide_pages.characters
        return (self.state.session if characters else None),characters

    def select_character(self,session,character):
        current,characters=self.character_options()
        if current is None or session!=current or (character is not None and character not in characters):
            return False
        if self.character!=character:
            self.character=character
            self.pages=self._visible_pages()
            self.page_index=0
            self.page_at=None
            self.pending=self.current=self.pages[0]
            self.flush(force=False)
        return True
    def set_display_override(self,frame):
        self.display_override=frame;self.override_sent=False;self.release_override_after_send=False;self.release_fallback=None
        if self.clock()<self.retry_at:return None
        return self.flush(force=False,allow_override_retry=True)
    def release_display_override(self,fallback=None):
        frame=self.current if self.current is not None else fallback
        if frame is None:
            self.display_override=None;self.override_sent=False;self.release_override_after_send=False;self.release_fallback=None
            return True
        self.display_override=frame;self.override_sent=False;self.release_override_after_send=True;self.release_fallback=fallback
        return self.flush(force=False)
    def flush(self,force=True,allow_override_retry=False):
        if self.release_override_after_send:
            self.display_override=self.current if self.current is not None else self.release_fallback
        frame=self.display_override if self.display_override is not None else self.pending
        if frame is None:return True
        if self.display_override is not None and not self.release_override_after_send:
            if self.override_sent and self.connected:return True
            if not allow_override_retry:return False
        if not force and self.clock()<self.retry_at:return False
        try:
            if not self.connected:self.display.open();self.connected=True
            self.display.send(frame);self.failures=0;self.retry_at=0;self.last_error=None
            if self.display_override is not None:
                self.override_sent=True
                if self.release_override_after_send:
                    self.display_override=None;self.override_sent=False;self.release_override_after_send=False;self.release_fallback=None;self.pending=None;self.page_at=self.clock()+self.page_seconds if len(self.pages)>1 else None
            else:
                self.pending=None;self.page_at=self.clock()+self.page_seconds if len(self.pages)>1 else None
            return True
        except (OSError,ValueError) as e:
            self.connected=False;self.override_sent=False;self.failures+=1;self.last_error=str(e)
            self.retry_at=self.clock()+min(30,2**min(self.failures-1,5))
            return False
    def tick(self):
        now=self.clock()
        if self.connected and hasattr(self.display,'present') and now>=self.probe_at:
            self.probe_at=now+5
            try:present=self.display.present()
            except (OSError,ValueError):present=False
            if not present:
                self.connected=False
                try:self.display.close()
                except (OSError,ValueError):pass
                if self.pending is None:self.pending=self.current
                self.retry_at=now+1
                self.last_error='Display disconnected'
        if self.state.mode=='play' and self.refresh_at and now>=self.refresh_at[0]:
            self.refresh_at=[t for t in self.refresh_at if t>now]
            fresh=page_sequence(self.game_pages(self.db,self.state.path,self.core))
            if fresh and changed(fresh,self.guide_pages):
                self.guide_pages=fresh
                visible=self._visible_pages()
                if changed(visible,self.pages):
                    self.pages=visible;self.page_index=0;self.page_at=None
                    self.pending=self.current=visible[0]
                elif self.character is None:
                    # Keep the rendered sequence and the catalog on the same cache.
                    self.guide_pages=self.pages
        if self.state.mode=='play' and self.pending is None and self.connected and self.page_at is not None and now>=self.page_at:
            self.page_index=(self.page_index+1)%len(self.pages)
            self.pending=self.current=self.pages[self.page_index]
            self.page_at=None
        return self.flush(force=False)
    def accept_text(self,text):return self.accept(parse(text))

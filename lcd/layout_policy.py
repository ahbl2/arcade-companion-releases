"""Conservative layout choice; display policy only, not mapping verification."""
from dataclasses import dataclass
SLOTS=frozenset(('1','2','3','4','5','6','start','select','joystick'))
@dataclass(frozen=True)
class Input:
    action:str
    status:str
def equivalent(a,b):
    return set(a)==set(b)==SLOTS and all(
        a[k].status in ('verified','unused') and b[k].status==a[k].status
        and a[k].action==b[k].action and bool(a[k].action.strip()) for k in SLOTS)
def choose(players,p1,p2,*,identity_verified=False,commands_verified=False,tips_verified=False):
    if not identity_verified or players not in (1,2):return 'fallback'
    if players==1:return 'single_tips'
    if equivalent(p1,p2):
        if commands_verified:return 'shared_moves'
        if tips_verified:return 'shared_tips'
        return 'shared_info'
    return 'dual'

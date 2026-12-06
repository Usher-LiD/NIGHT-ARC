"""Add the keyboard OSD to a private build copy of the native display controller."""
from pathlib import Path

def edit(file, pairs):
    p=Path(file)
    text=p.read_text()
    for old,new in pairs:
        if text.count(old)!=1: raise ValueError(old)
        text=text.replace(old,new)
    p.write_text(text)

edit("src/v13d1_follow.inc",[
    ("static int v13c1_follow_trial(", '#include "keyboard-osd.inc"\nstatic int v13c1_follow_trial('),
    ("if(v13c1_start(&session,0,1))","if(v13c1_start(&session,0,osd_profile ? osd_profile : 1))"),
    ("if(initial_profile!=1)", "if(initial_profile!=(osd_profile ? osd_profile : 1))"),
    ("if(monotonic_now.tv_sec-monotonic_start.tv_sec>=duration)break;", """int elapsed=monotonic_now.tv_sec-monotonic_start.tv_sec;
        if(osd_profile && (osd_tick(&session,elapsed) || elapsed>=duration)){rc=0;goto done;}
        if(elapsed>=duration)break;"""),
    ("(transitions%2==0)?2:1","3-v13c1_profile(&session.baseline)"),
])
edit("src/v13d1_auto.c",[
    ('if(argc==3 && strcmp(argv[1],"--follow-trial")==0)', '''if(argc==3 && !strcmp(argv[1],"--keyboard-osd")){
        osd_profile=!strcmp(argv[2],"film") ? 2 : !strcmp(argv[2],"menu") ? 1 : 0;
        if(!osd_profile || (keyboard=osd_open_keyboard())<0)return 2;
        int result=v13c1_follow_trial("300");
        close(keyboard);
        return result;
    }
    if(argc==3 && strcmp(argv[1],"--follow-trial")==0)''')
])

"""Adapt the tested native controller for a systemd-owned foreground process."""
from pathlib import Path

p=Path("src/v13d1_follow.inc")
s=p.read_text()
for old,new in [
    ("if(access(V13D1_ARM,F_OK)!=0)", "if(!appliance && access(V13D1_ARM,F_OK)!=0)"),
    ('if(system("systemctl is-active --quiet kodi.service', 'if(!appliance && system("systemctl is-active --quiet kodi.service'),
    ("alarm((unsigned)duration+20);","if (!appliance) alarm((unsigned)duration+20);"),
    (" || elapsed>=duration)", " || (!appliance && elapsed>=duration))"),
    ("if(elapsed>=duration)break;", "if(!appliance && elapsed>=duration)break;"),
    ("if(transitions>=V13D1_MAX_REARMS)", "if(!appliance && transitions>=V13D1_MAX_REARMS)"),
    ("if(transitions==V13D1_MAX_REARMS &&","if(!appliance && transitions==V13D1_MAX_REARMS &&"),
]:
    if s.count(old)!=1: raise ValueError(old)
    s=s.replace(old,new)
p.write_text(s)
p=Path("src/v13d1_auto.c");s=p.read_text()
s=s.replace('if(argc==3 && !strcmp(argv[1],"--keyboard-osd"))','if(argc==3 && (!strcmp(argv[1],"--keyboard-osd") || !strcmp(argv[1],"--appliance")))')
s=s.replace('        osd_profile=!strcmp','        appliance=!strcmp(argv[1],"--appliance");\n        osd_profile=!strcmp')
s=s.replace('if(!osd_profile || (keyboard=osd_open_keyboard())<0)return 2;', 'keyboard=osd_open_keyboard();\n        if(!osd_profile || (keyboard<0 && !appliance))return 2;')
p.write_text(s)
p=Path("src/keyboard-osd.inc");s=p.read_text()
s=s.replace('static int osd_profile,','static int appliance;\nstatic int osd_profile,')
s=s.replace('    int changed=0;', '''    int changed=0;
    if (keyboard<0 && appliance) keyboard=osd_open_keyboard();''')
s=s.replace('case KEY_ENTER: case KEY_KPENTER:', 'case KEY_OK: case KEY_ENTER: case KEY_KPENTER:')
s=s.replace('case KEY_ESC:', 'case KEY_BACK: case KEY_ESC:')
s=s.replace('if (!glob("/dev/input/by-id/usb-*-event-kbd", 0, NULL, &paths))', 'if (!glob("/dev/input/by-path/*-event-kbd", 0, NULL, &paths))')
s=s.replace('    globfree(&paths);','''    globfree(&paths);
    if (fd<0 && !glob("/dev/input/by-id/*-event-kbd",0,NULL,&paths)) {
        if (paths.gl_pathc) fd=open(paths.gl_pathv[0],O_RDONLY|O_NONBLOCK|O_CLOEXEC);
        globfree(&paths);
    }''')
p.write_text(s)

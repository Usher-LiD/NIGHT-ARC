"""Let the opt-in trial use one foreground session for capture and display."""
from pathlib import Path


def replace(path, old, new):
    file = Path(path)
    source = file.read_text()
    if source.count(old) != 1:
        raise ValueError(old)
    file.write_text(source.replace(old, new))


main = "src/v13d1_auto.c"
follow = "src/v13d1_follow.inc"
# A PQ input can have a native SDR picture when TX follows an SDR-only sink.
# Check the on-wire transfer and gamut as a pair in the native unmute gate.
anchor='int mode=0,have_eotf=0,have_color=0;'
replace(follow,anchor,anchor+'''
    const char *sdr_sink = getenv("NAC_SINK_SDR_ONLY");
    int allow_sdr = profile == 2 && sdr_sink && !strcmp(sdr_sink, "1");
    int sdr_eotf = 0, sdr_gamut = 0;''')
anchor='if(!strncmp(b,"EOTF:",5)){'
replace(follow,anchor,anchor+'\n            if (strstr(b,"SDR")) sdr_eotf=1;')
anchor='if(!strncmp(b,"Colourimetry:",13)){'
replace(follow,anchor,anchor+'\n            if (strstr(b,"BT.709") || strstr(b,"BT.2020")) sdr_gamut=1;')
replace(follow,'return mode && have_eotf && have_color;',
        'return mode && ((have_eotf && have_color) || (allow_sdr && sdr_eotf && sdr_gamut));')
# For the external CE's 2160p60 YUV420 menu, T7 reports horizontal sample
# pairs (1920/2200), while the DRM mode is expressed in pixels (3840/4400).
replace(main, 'rx_info tmp={0};', 'rx_info tmp={0}; bool rx420=false;')
anchor = 'if (!strcmp(s,"Color Space: 1-YUV422")) tmp.rx_yuv422=1;'
replace(main, anchor, anchor + '\n            if (!strcmp(s,"Color Space: 3-YUV420")) rx420=true;')
anchor = '        if(verbose)printf("RX_INFO_PATH='
replace(main, anchor, '''        if (rx420 && tmp.h==1920 && tmp.v==2160 && tmp.ht==2200 && tmp.vt==2250) {
            tmp.h *= 2;
            tmp.ht *= 2;
        }
''' + anchor)
replace(main, '|| !strcmp(argv[1],"--owner-current")))',
        '|| !strcmp(argv[1],"--owner-current") || !strcmp(argv[1],"--foreground-current")))')
replace(main, 'capture_current = !strcmp(argv[1],"--owner-current");',
        '''appliance = !strcmp(argv[1],"--foreground-current");
        if (appliance) osd_profile = 2;
        capture_current = appliance || !strcmp(argv[1],"--owner-current");''')
replace(follow, "if (capture_current) {", "if (capture_current && !appliance) {")
anchor = "static int v13c1_start("
replace(follow, anchor, "static int wait_foreground_reader(v13c1_session *, const rx_info *);\n" + anchor)
anchor = "if (stop_requested || !capture_armed || read_rx_info(&live,false)"
replace(follow, anchor, """if (wait_foreground_reader(s, &r)) return -1;
        """ + anchor)
anchor = '#include "keyboard-osd.inc"'
replace(follow, anchor, anchor + '''
static int wait_foreground_reader(v13c1_session *s, const rx_info *rx)
{
    if (!appliance || !capture_current) return 0;
    const char *ready = getenv("NIGHT_ARC_READER_READY");
    if (!ready || !*ready) return -1;
    s->baseline = *rx;
    if (s_panel_requested() && panel_pid<=0 && open_overlay(s)) return -1;
    presenter_tick(s);
    if (presenter_pid <= 0) return -1;
    for (int i=0; i<300 && !stop_requested; ++i) {
        FILE *fp = fopen(ready, "r");
        if (fp) {
            unsigned long long epoch = 0;
            int valid = fscanf(fp,"%llu",&epoch)==1 && epoch==capture_epoch;
            fclose(fp);
            return valid ? 0 : -1;
        }
        if (errno != ENOENT) return -1;
        sleep_ms(50);
    }
    return -1;
}
''')
start = "if(v13c1_start(&session,0,osd_profile ? osd_profile : 1))goto done;"
replace(follow, start, '''if (appliance && capture_current && (capture_prepare(&session) || stop_requested)) goto done;
    ''' + start + '''
    if (appliance && capture_current) {
        if (capture_verify_started()) goto done;
        printf("NAC_OWNER_WRITER_STARTED epoch=%llu\\n", capture_epoch);
        fflush(stdout);
    }''')
# This trial owns one epoch. A signal change must tear it down without
# rearming another writer or opening a new pool on the old epoch.
replace(follow, "if (expected_next_profile != 2 || transitions ||",
        "if (appliance || expected_next_profile != 2 || transitions ||")
replace(follow, "if(!appliance && elapsed>=duration)break;",
        "if((!appliance || (capture_current && !playback)) && elapsed>=duration)break;")
replace(follow, "char *end=NULL;long duration=strtol(secarg,&end,10);",
        '''const char *session_mode = getenv("NIGHT_ARC_PLAYBACK");
    bool playback = appliance && capture_current && session_mode && !strcmp(session_mode,"1");
    char *end=NULL;long duration=strtol(secarg,&end,10);''')
# The foreground capture supervisor terminates a single stable timing after
# checking the reader, audit and final flip. The four-edge test is independent.
anchor = "    if(hold_to_end)printf("
replace(follow, anchor, """    if(appliance && capture_current && stop_requested && transitions==0){
        rc=0;
        goto done;
    }
""" + anchor)

# Select the movie owner at a confirmed input transition, before opening a
# native movie route or issuing its modeset. Code 78 is returned only after
# the menu owner released its resources. The original entry points are kept
# for diagnostics and for native fallback after a movie setup failure.
anchor = "static int v13c1_start("
replace(follow, anchor, '''static int film_entry;
static int film_kind;
static bool select_film_owner(const rx_info *r)
{
    if (!appliance || capture_current || !getenv("NIGHT_ARC_SELECT_FILM") ||
        getenv("NIGHT_ARC_SKIP_INITIAL_FILM") ||
        r->h != 3840 || r->v != 2160 || !r->rx_yuv422 || r->rate100 < 2390 || r->rate100 > 2409)
        return false;
    FILE *f = fopen("/sys/class/hdmirx/hdmirx0/hdmi_hdr_status", "r");
    if (!f) return false;
    char hdr[64] = {0};
    bool valid = fscanf(f, "%63s", hdr) == 1;
    fclose(f);
    film_kind = 0;
    if (valid && v13c1_profile(r)==2 && (!strcmp(hdr, "HDR10-GAMMA_ST2084") ||
        (getenv("NAC_HDR10PLUS_QUEUE") && !strcmp(hdr, "HDR10Plus"))))
        film_kind = 78;
    if (valid && getenv("NIGHT_ARC_LL422_PLAYER") && !strcmp(hdr, "DolbyVision-Lowlatency"))
        film_kind = 79;
    return film_kind != 0;
}
''' + anchor)
anchor = "    int got_profile=v13c1_profile(&r);"
replace(follow, anchor, '''    if (select_film_owner(&r)) { film_entry=true; return -1; }
''' + anchor)
anchor = "        double rearm_begin=v13d1_now_sec();"
replace(follow, anchor, '''        unsetenv("NIGHT_ARC_SKIP_INITIAL_FILM");
        if(act==V13B_SWITCH_CONFIRMED && live && select_film_owner(&sample)){
            film_entry=true; goto done;
        }
''' + anchor)
anchor = "if(v13c1_start(&session,1,expected_next_profile)==0){ready=1;break;}"
replace(follow, anchor, anchor + "\n            if(film_entry)goto done;")
# HDR metadata can arrive after the new native timing is already visible.
# The native OSD stays unavailable until the movie owner takes this signal.
anchor = "    unsigned ticks=0, recovered=0,"
replace(follow, anchor, "    unsigned film_samples=0;\n" + anchor)
# SDR menus and HDR movies can have the same geometry and cadence. The
# hardware switches its output EOTF without reopening VDIN in that case.
# Qualify unmuting against consecutive samples of the live native profile.
anchor = "    unsigned film_samples=0;"
replace(follow, anchor, "    int recovery_profile=0;\n" + anchor)
anchor = "            if(mute_owned && prev_candidate){recovered=0;}"
replace(follow, anchor, '''            int profile=v13c1_profile(&session.baseline);
            if(appliance && !capture_current)profile=v13c1_profile(&sample);
            if(prev_candidate || profile!=recovery_profile)recovered=0;
            recovery_profile=profile;''')
anchor = "if(mute_owned && ++recovered>=5 &&"
replace(follow, anchor, "if(mute_owned && profile && ++recovered>=5 &&")
anchor = "v13c1_profile(&session.baseline)) &&\n               v13d1_rx_phy_ready()"
replace(follow, anchor, "profile) &&\n               v13d1_rx_phy_ready()")
anchor = '                printf("V13D1_RECOVERED_SAME_TIMING_NO_REARM=1'
replace(follow, anchor, '''                if(appliance && !capture_current)
                    printf("NAC_NATIVE_UNMUTE input=%s profile=%d startup_profile=%d\\n",
                           sample.eotf,profile,v13c1_profile(&session.baseline));
''' + anchor)
anchor = "        }else recovered=0;"
replace(follow, anchor, anchor + '''
        if(act==V13B_KEEP && live && !mute_owned && select_film_owner(&sample)){
            if(++film_samples>=3){film_entry=true; goto done;}
        }else film_samples=0;''')
anchor = "    if(v13c1_teardown(&session)!=0 && rc==0)rc=7;"
replace(follow, anchor, '''    if(film_entry)rc=0;
''' + anchor)
anchor = "    close(dfd);"
replace(follow, anchor, '''    if(film_entry && !rc && vfm_has_route()==0 && access(V13D1_OWNER,F_OK)!=0)
        rc=film_kind;
''' + anchor)

# Hold the Dolby core and connector only for the active standard-DV input.
replace(main, "depth,rx_yuv422;", "depth,rx_yuv422,rx_rgb;")
anchor = 'if (!strcmp(s,"Color Space: 1-YUV422")) tmp.rx_yuv422=1;'
replace(main, anchor, anchor+'\n            if (!strcmp(s,"Color Space: 0-RGB")) tmp.rx_rgb=1;')
anchor = "static int v13d1_tx_ready("
replace(follow, anchor, '#include "tv-led.inc"\nstatic struct tv_led_session tv_led;\n'+anchor)
anchor = "    fclose(f);return mode &&"
replace(follow, anchor, "    fclose(f);\n    if (tv_led.active) return mode && tv_led_wire_ready();\n    return mode &&")
anchor = "    s->started=1;"
replace(follow, anchor, anchor+'''
    if (appliance && access(NAC_DV_DRAIN,F_OK)==0 && tv_led_drain()) return -1;
    if (appliance && !capture_current && tv_led_wanted(&r) && tv_led_enter(s->dfd,&tv_led)) return -1;
    ''')
anchor = "    if(s->started){"
replace(follow, anchor, anchor+"\n        if(tv_led_leave(s->dfd,&tv_led)) failed=1;")
anchor = "    unsigned film_samples=0;"
replace(follow, anchor, "    unsigned tv_led_edge=0;\n"+anchor)
anchor = "        if(act==V13B_KEEP){"
replace(follow, anchor, '''        if(act==V13B_KEEP && live && appliance && !capture_current){
            bool standard=tv_led_wanted(&sample);
            if(standard==tv_led.active) tv_led_edge=0;
            else if(++tv_led_edge>=3){
                tv_led_edge=0;
                if(standard ? tv_led_enter(session.dfd,&tv_led) :
                              tv_led_leave(session.dfd,&tv_led)) goto done;
            }
        } else tv_led_edge=0;
''' + anchor)

#include <linux/input.h>
#include <glob.h>
#include "osd-art.h"
#include "hdmi-color.h"

static int osd_profile, keyboard = -1, visible = 1, last_second = -1;
static unsigned last_fb;
#define OSD_ASSET(name) (scale==2 ? name##_uhd : name)
static int osd_open_keyboard(void)
{
    glob_t paths = {0};
    int fd = -1;
    if (!glob("/dev/input/by-id/usb-*-event-kbd", 0, NULL, &paths)) {
        for (size_t i = 0; i < paths.gl_pathc && fd < 0; i++)
            fd = open(paths.gl_pathv[i], O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    }
    globfree(&paths);
    return fd;
}

/* Only the card rectangle is touched. All other pixels retain alpha zero. */
static void osd_draw(v13c1_session *s, int second)
{
    int scale = s->fb.width >= 3840 ? 2 : 1;
    int left = 48 * scale, top = s->fb.height - 168 * scale;
    const unsigned char *card = v13c1_profile(&s->baseline)==2 ? OSD_ASSET(film) : OSD_ASSET(menu);
    for (int y = 0; y < 120*scale; y++) {
        uint32_t *row = (uint32_t *)((char *)s->mem + (top+y)*s->dumb.pitch) + left;
        for (int x = 0; x < 528*scale; x++) {
            int u=x/scale, v=y/scale;
            unsigned ink=card[y*528*scale+x];
            if (u>=461 && u<506 && v>=10 && v<38) {
                int place=(u-461)/15;
                int div=place==0 ? 100 : place==1 ? 10 : 1;
                ink=OSD_ASSET(digits)[second/div%10][(y-10*scale)*15*scale+(x-461*scale)%(15*scale)];
            }
            unsigned gray=28+ink*215/255;
            row[x]=visible ? (u<4 ? 0xff7bd1ff : 0xff000000 | gray*0x010101) : 0;
        }
    }
}

enum osd_page { STATUS, NAVIGATION, INPUT_SIGNAL };
static enum osd_page page;
static int settings_selected;

static void status_value(char *dst, size_t size, const char *value)
{
    size_t n=strcspn(value,"\r\n");
    if (n && n<size) { memcpy(dst,value,n); dst[n]='\0'; }
}

static void status_text(unsigned char *panel, int scale, int y, const char *text)
{
    for (int col=0; text[col] && 146+(col+1)*12<=528; col++) {
        unsigned c=(unsigned char)text[col];
        if (c<32 || c>126) c='?';
        for (int row=0;row<26*scale;row++)
            memcpy(panel+(y*scale+row)*528*scale+(146+col*12)*scale,
                   OSD_ASSET(ascii_glyphs)+(row*95+c-32)*12*scale,12*scale);
    }
}

static void current_status_panel(unsigned char *panel, int scale, int vfd)
{
    rx_info rx={0};
    char line[160], value[96], rxcolor[24]="--";
    char txmode[32]="--", txdepth[16]="--", txcolor[24]="--", txhdr[32]="--";
    char txgamut[32]="--";
    memcpy(panel,OSD_ASSET(current_status),sizeof(current_status)*scale*scale);
    if (!read_rx_info(&rx,false)) {
        FILE *f=fopen(rx.path,"r");
        if (f) {
            while (fgets(line,sizeof(line),f))
                if (!strncmp(line,"Color Space:",12)) {
                    const char *dash=strchr(line,'-');
                    if (dash) status_value(rxcolor,sizeof(rxcolor),dash+1);
                }
            fclose(f);
        }
        snprintf(value,sizeof(value),"%dx%d  %d.%02d Hz",rx.h,rx.v,rx.rate100/100,rx.rate100%100);
        status_text(panel,scale,53,value);
        snprintf(value,sizeof(value),"%.10s %.8s %.12s",rxcolor,
                 !strcmp(rx.eotf,"SMPTE_ST_2048") ? "PQ" : rx.eotf[0] ? rx.eotf : "--",
                 night_arc_avi_gamut(vfd));
        status_text(panel,scale,80,value);
    } else status_text(panel,scale,53,"--");
    FILE *f=fopen("/sys/class/amhdmitx/amhdmitx0/config","r");
    if (f) {
        while (fgets(line,sizeof(line),f)) {
            if (!strncmp(line,"VIC:",4)) { int vic; if (sscanf(line+4,"%d %31s",&vic,txmode)!=2) strcpy(txmode,"--"); }
            else if (!strncmp(line,"Colour depth: ",14)) status_value(txdepth,sizeof(txdepth),line+14);
            else if (!strncmp(line,"Colourspace: ",13)) status_value(txcolor,sizeof(txcolor),line+13);
            else if (!strncmp(line,"EOTF: ",6)) status_value(txhdr,sizeof(txhdr),line+6);
            else if (!strncmp(line,"Colourimetry: ",14)) status_value(txgamut,sizeof(txgamut),line+14);
        }
        fclose(f);
    }
    status_text(panel,scale,168,txmode);
    snprintf(value,sizeof(value),"%.8s %.7s %.8s",txcolor,txdepth,txhdr);
    status_text(panel,scale,195,value);
    status_text(panel,scale,213,txgamut);
}

static void osd_draw_panel(v13c1_session *s)
{
    static unsigned char live[sizeof(current_status_uhd)];
    const int scale=s->fb.width>=3840 ? 2 : 1;
    const int top=s->fb.height-412*scale;
    const unsigned char *panel=settings_selected ? OSD_ASSET(nav_settings) : OSD_ASSET(nav_signal);
    int height=156;
    if (page==INPUT_SIGNAL) {
        current_status_panel(live,scale,s->vfd);
        panel=live;
        height=240;
    }
    for (int y=0;y<240*scale;y++) {
        uint32_t *row=(uint32_t *)((char *)s->mem+(top+y)*s->dumb.pitch)+48*scale;
        int v=y-(240-height)*scale;
        for (int x=0;x<528*scale;x++) {
            if (!visible || page==STATUS || v<0) { row[x]=0; continue; }
            unsigned gray=28+panel[v*528*scale+x]*215/255;
            row[x]=0xff000000 | gray*0x010101;
        }
    }
}

static int osd_tick(v13c1_session *s, int second)
{
    struct input_event ev;
    int changed=0;
    while (read(keyboard,&ev,sizeof(ev))==(ssize_t)sizeof(ev)) {
        if (ev.type!=EV_KEY || ev.value!=1) continue;
        if (ev.code==KEY_F10) return 1;
        switch (ev.code) {
        case KEY_I: visible=!visible; page=STATUS; break;
        case KEY_ESC:
            if (page==INPUT_SIGNAL) page=NAVIGATION;
            else if (page==NAVIGATION) page=STATUS;
            else visible=0;
            break;
        case KEY_UP: case KEY_DOWN:
            if (!visible || page!=NAVIGATION) continue;
            settings_selected=!settings_selected;
            break;
        case KEY_ENTER: case KEY_KPENTER:
            visible=1;
            if (page==STATUS) { page=INPUT_SIGNAL; settings_selected=0; }
            else if (page==NAVIGATION && settings_selected) {
                puts("NAC_OPEN_CE_SETTINGS");
                return 1;
            } else page=INPUT_SIGNAL;
            break;
        default: continue;
        }
        changed=1;
        printf("NAC_OSD_KEY visible=%d page=%d settings=%d\n",visible,page,settings_selected);
    }
    if (last_fb!=s->fb.fb_id || changed || (visible && second!=last_second)) {
        osd_draw(s,second);
        if (changed || last_fb!=s->fb.fb_id || page==INPUT_SIGNAL) osd_draw_panel(s);
        if (last_fb!=s->fb.fb_id)
            printf("NAC_OSD_ACTIVE fb=%u width=%u height=%u\n",s->fb.fb_id,s->fb.width,s->fb.height);
        last_fb=s->fb.fb_id;
        last_second=second;
    }
    return 0;
}

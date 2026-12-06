/* Enumerate each event node once; by-path aliases may prefer an idle IR receiver
 * or name the same physical keyboard twice. Only keep navigation-capable devices. */
#include <sys/stat.h>
static int nav_fds[32];
static int nav_count;
static time_t nav_scan;
static ssize_t read_navigation(int primary, struct input_event *ev)
{
    if (!appliance) return read(primary,ev,sizeof(*ev));
    time_t now=time(NULL);
    if (now!=nav_scan) {
        nav_scan=now;
        glob_t nodes={0};
        if (!glob("/dev/input/event*",0,NULL,&nodes)) {
            for(size_t i=0;i<nodes.gl_pathc && nav_count<32;i++) {
                struct stat node,opened;
                if(stat(nodes.gl_pathv[i],&node)) continue;
                int known=0;
                for(int j=0;j<nav_count;j++)
                    if(!fstat(nav_fds[j],&opened) && opened.st_ino==node.st_ino && opened.st_dev==node.st_dev) known=1;
                if(known) continue;
                int fd=open(nodes.gl_pathv[i],O_RDONLY|O_NONBLOCK|O_CLOEXEC);
                if(fd<0) continue;
                unsigned char keys[(KEY_MAX+8)/8]={0};
                if(ioctl(fd,EVIOCGBIT(EV_KEY,sizeof(keys)),keys)>0 &&
                   ((keys[KEY_ENTER/8] & (1u<<(KEY_ENTER%8))) ||
                    (keys[KEY_OK/8] & (1u<<(KEY_OK%8))) ||
                    (keys[KEY_F10/8] & (1u<<(KEY_F10%8))))) nav_fds[nav_count++]=fd;
                else close(fd);
            }
        }
        globfree(&nodes);
    }
    for(int j=0;j<nav_count;j++) {
        ssize_t n=read(nav_fds[j],ev,sizeof(*ev));
        if(n==(ssize_t)sizeof(*ev)) return n;
        if(n==0 || (n<0 && errno!=EAGAIN && errno!=EINTR)) {
            close(nav_fds[j]); nav_fds[j--]=nav_fds[--nav_count];
        }
    }
    return -1;
}

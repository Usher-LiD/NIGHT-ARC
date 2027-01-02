"""Attach the installed OSD to the trial presenter's existing ARGB framebuffer."""
import ctypes
from contextlib import ExitStack
import mmap
import os
import signal
import sys


if __name__=="__main__":
    try:
        os.sched_setaffinity(0, {0, 1, 2, 3})
    except (AttributeError, OSError):
        pass
    release,parent,drm,vdin,ready,width,height,pitch,offset=sys.argv[1:]
    if ctypes.CDLL(None).prctl(1,signal.SIGTERM,0,0,0) or os.getppid()!=int(parent):
        sys.exit(1)
    # Prefer the candidate status backend staged beside this entry point.
    # The installed release supplies the renderer, navigation and fonts.
    sys.path.insert(1,release)
    from overlay import WaitingOverlay
    # The installed panel obtains the input's AVI attributes from fd 202.
    # Use a duplicate of the live capture session, never reopen VDIN.
    os.dup2(int(vdin),202)
    with ExitStack() as resources:
        if marker:=os.environ.get("NAC_LL422_PANEL_DAMAGE"):
            from nac_ll422_panel_buffer import track_paint
            damage=resources.enter_context(open(marker,"r+b",buffering=0))
            shadow=None
            if os.environ.get("NAC_LL422_CACHED_PANEL")=="1":
                from nac_ll422_panel_shadow import PIXELS, shadow_geometry
                _, _, sw, sh = shadow_geometry(int(width), int(height))
                shadow=resources.enter_context(mmap.mmap(damage.fileno(),PIXELS + 4 * sw * sh))
            WaitingOverlay=track_paint(WaitingOverlay,damage.fileno(),shadow)
        ui=WaitingOverlay(*map(int,(drm,width,height,pitch,offset)))
        if not ui.resume_panel():
            ui.view="hidden"
        elif getattr(ui,"view","status") not in ("menu","mini_hud"):
            ui.view="menu"
        ui.draw()
        os.write(int(ready),b"1")
        os.close(int(ready))
        try:
            ui.loop()
        finally:
            ui.clear_panel()

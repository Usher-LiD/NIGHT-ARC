"""Extend the reset-and-drain kernel with an opt-in, session-scoped playback mode."""
from pathlib import Path

vdin = Path("common_drivers/drivers/media/vin/tvin/vdin")
drv, hdr, vf = (vdin / name for name in ("vdin_drv.c", "vdin_vf.h", "vdin_vf.c"))


def replace(path, old, new):
    data = path.read_text()
    if data.count(old) != 1:
        raise ValueError((path, old))
    path.write_text(data.replace(old, new))


anchor = "module_param(nac_trial_frames, uint, 0600);"
replace(drv, anchor, anchor + "\nstatic bool nac_playback;\nmodule_param(nac_playback, bool, 0600);")
replace(hdr, "unsigned int retained, outstanding,", "bool playback;\n        unsigned int retained, outstanding,")
anchor = "for (i = 0; i < 10; i++)\n            devp->vfp->nac_hold.burst[i].address"
replace(drv, anchor, "devp->vfp->nac_hold.playback = READ_ONCE(nac_playback);\n        " + anchor)
limit = "fp->nac_hold.retained < (READ_ONCE(nac_trial_frames) == 2160 ? 2160 : 360)"
replace(drv, limit, "(fp->nac_hold.playback || " + limit + ")")
# Stop uses retained as evidence that this epoch actually delivered a frame.
replace(drv, "fp->nac_hold.retained++;",
        "if (!fp->nac_hold.playback || !fp->nac_hold.retained)\n                                fp->nac_hold.retained++;")
for path, pool, event in ((vf,"p","nac_burst_return"),(vf,"p","nac_burst_reuse"),
                          (vf,"p","nac_queue_display"),(drv,"p","nac_queue_gpu"),
                          (drv,"fp","nac_burst_hold"),(drv,"fp","nac_stream_rewrite")):
    anchor = 'pr_info("' + event + ' epoch='
    replace(path, anchor, f"if (!{pool}->nac_hold.playback)\n                " + anchor)

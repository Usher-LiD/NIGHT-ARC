"""Apply the T7 changes only in the route-recovery candidate build tree."""
from pathlib import Path
import re
import sys

root = Path("common_drivers/drivers/media/vin/tvin/vdin")
drv = root / "vdin_drv.c"
vf = root / "vdin_vf.c"
source = drv.read_text()


def replace(text, old, new, count=1):
    if text.count(old) != count:
        raise ValueError(old)
    return text.replace(old, new)


# Keep the armed epoch for the final audit when stop wins the race with the
# first publish. Historically begin_stop discarded all ten addresses here.
frames = vf.read_text()
for cond, reason in (("!p->nac_hold.entry", "stop_before_hold"),
                     ("!p->nac_hold.live_claimed", "close")):
    old = f'if ({cond} && !p->nac_hold.retained)\n\t\trelease_slot_locked(p, "{reason}");'
    frames = replace(frames, old, old.replace("&& !p->nac_hold.retained",
                     "&& !p->nac_hold.retained && !p->nac_hold.playback"))
vf.write_text(frames)

source = replace(source, "bool arc_reset_drained,", "unsigned long nac_claimed_once;\n    bool arc_reset_drained,")
source = replace(source, "                s->claimed = !release;",
                 "                if (!release)\n                    b->nac_claimed_once |= BIT(id[1]);\n                s->claimed = !release;")
a = source.index("static void arc_capture_quiet(")
z = source.index("static void arc_finish_stop(", a)
part = source[a:z]
part = replace(part, "    bool gpu;", """    bool gpu, empty_hdr;
    unsigned long leased = 0, claimed = 0, pending = 0, canceled = 0;
    unsigned int retained, outstanding;
    u64 hold_epoch;
    bool fifo_empty;""")
part = replace(part, "                slot->gpu_done = true;",
               "                canceled |= BIT(i);\n                slot->gpu_done = true;")
part = replace(part, "    gpu = fp->nac_hold.epoch == b->view.epoch && fp->nac_hold.retained &&",
"""    hold_epoch = fp->nac_hold.epoch;
    retained = fp->nac_hold.retained;
    outstanding = fp->nac_hold.outstanding;
    empty_hdr = d->nac_session_file && b->stop_entered && b->ever_start_attempted &&
                b->view.stride_bytes == NAC_AMLY422_STRIDE &&
                b->view.num_slots == ARRAY_SIZE(fp->nac_hold.burst) &&
                fp->nac_hold.playback && !retained && !b->nac_claimed_once &&
                !fp->nac_hold.entry;
    for (i = 0; i < ARRAY_SIZE(fp->nac_hold.burst); i++) {
        typeof(fp->nac_hold.burst[0]) *s = &fp->nac_hold.burst[i];
        if (s->leased)
            leased |= BIT(i);
        if (s->claimed)
            claimed |= BIT(i);
        if (s->leased && !s->gpu_done)
            pending |= BIT(i);
        if (empty_hdr && (!s->address || s->address != b->view.slots[i].mif_paddr ||
                          s->entry || s->leased || s->claimed || s->returned || s->gpu_done))
            empty_hdr = false;
    }
    gpu = hold_epoch == b->view.epoch && (retained || empty_hdr) &&""")
part = replace(part, "    b->arc_gpu = gpu && kfifo_is_empty(&nac_frame_fifo);",
               "    fifo_empty = kfifo_is_empty(&nac_frame_fifo);\n    b->arc_gpu = gpu && fifo_empty;")
part = replace(part, "    b->arc_mif = ", """    pr_info("nac_gpu_stop epoch=%llu hold_epoch=%llu retained=%u outstanding=%u ever=%#lx leased=%#lx claimed=%#lx pending=%#lx canceled=%#lx fifo_empty=%u empty_hdr=%u gpu=%u\\n",
            b->view.epoch, hold_epoch, retained, outstanding, b->nac_claimed_once,
            leased, claimed, pending, canceled, fifo_empty, empty_hdr, b->arc_gpu);
    b->arc_mif = """)
source = source[:a] + part + source[z:]

marker = '#include "vdin_drv.h"'
guard = Path(__file__).with_name("native-vsync-recovery.inc").read_text()
source = replace(source, marker, marker + '\n#include <linux/irq.h>\n' + guard)
a = source.index("irqreturn_t vdin_isr(int irq, void *dev_id)\n{")
z = source.index("devp->irq_cnt++;", a)
source = source[:z] + "if (nac_native_vsync_flood(irq))\n\t\treturn IRQ_HANDLED;\n\n\t" + source[z:]
if sys.argv[1:] not in ([], ["--hdr-exit"]):
    raise ValueError(sys.argv[1:])
guard_hdr = "true" if sys.argv[1:] else "false"
source, count = re.subn(r"(viu_hw_irq != 0\) \{\n(\t+)/\*enable irq \*/\n)(\t+)enable_irq\(devp->irq\);",
                        rf"\1\3nac_native_vsync_start(devp, {guard_hdr});\n\3enable_irq(devp->irq);", source)
assert count == 2, count
stop = source.index("void vdin_stop_dec(struct vdin_dev_s *devp)\n{")
n = source.index("\tdisable_irq(devp->irq);", stop) + len("\tdisable_irq(devp->irq);")
source = source[:n] + "\n\tnac_native_vsync_stop(devp);" + source[n:]
source = replace(source, "\n\t\tfree_irq(devp->irq, (void *)devp);",
                 "\n\t\tnac_native_vsync_stop(devp);\n\t\tfree_irq(devp->irq, (void *)devp);", 3)
remove = source.index("static int vdin_drv_remove(struct platform_device *pdev)\n{")
n = source.index("devp = platform_get_drvdata(pdev);", remove) + len("devp = platform_get_drvdata(pdev);")
source = source[:n] + "\n\tnac_native_vsync_stop(devp);" + source[n:]
drv.write_text(source)

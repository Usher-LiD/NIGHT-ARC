"""Enable guarded pool retirement in the explicit T7 two-playback trial."""
from pathlib import Path
import argparse

parser = argparse.ArgumentParser()
parser.add_argument("--reset-stop", action="store_true")
args = parser.parse_args()

media = Path("common_drivers/drivers/media")
drv = media / "vin/tvin/vdin/vdin_drv.c"
video = media / "video_sink/video.c"
receiver = media / "nac_core/nac_core_receiver.c"
here = Path(__file__).parent


def edit(text, old, new, count=1):
    if text.count(old) != count:
        raise ValueError(old)
    return text.replace(old, new)


s = drv.read_text()
s = "#include <linux/of_address.h>\n" + s
s = edit(s, "bool stop_entered;", "bool arc_last, arc_cleared, arc_mif, arc_gpu, arc_display, arc_retired;\n    bool stop_entered;")
s = edit(s, "rdma_config(devp->rdma_handle,", "arc_submit_config(devp,", 3)
a = "__maybe_unused static void vdin_rdma_irq(void *arg)"
s = edit(s, a, (here / "rdma-stop-gate.inc").read_text() + "\n" + a)
s = edit(s, "if (vfe)\n\t\tvdin_frame_write_ctrl_set(devp, vfe, 0);",
         "if (vfe) {\n\t\tvdin_frame_write_ctrl_set(devp, vfe, 0);\n\t\tarc_open_config(devp);\n\t}")
a = 'arc_wr_sample(d, "end_wait", slot);'
s = edit(s, a, a + "\n    d->nac_binding->arc_last = matched >= 2;")
s = edit(s, "arc_wait_last_write(devp);", "arc_wait_last_write(devp);\n\tarc_seal_config(devp);")
a = "static void vdin_nac_sample_stop("
s = edit(s, a, (here / "retire-pool.inc").read_text() + "\n" + a)
a = "vdin_hw_close(devp);\n\tif (devp->nac_ext_pool"
s = edit(s, a, "vdin_hw_close(devp);\n\tarc_capture_quiet(devp);\n\tif (devp->nac_ext_pool")
a = "vdin_cma_release(devp);\n#endif\n\tif (!IS_ERR_OR_NULL(vdin1_devp))"
s = edit(s, a, a.replace("if (!IS_ERR", "arc_finish_stop(devp);\n\tif (!IS_ERR"))
s = edit(s, "devp->nac_session_file != file || READ_ONCE(binding->ever_start_attempted) ||",
         "devp->nac_session_file != file ||\n        (READ_ONCE(binding->ever_start_attempted) && !binding->arc_retired) ||")
s = edit(s, "extern void amvideo_arc_light_stop", "extern bool amvideo_arc_light_stop")
s = edit(s, "    amvideo_arc_light_stop(&devp", "    devp->nac_binding->arc_display = amvideo_arc_light_stop(&devp")

# An old reader blocked in poll must wake even when the input stops mid-film.
a = "__poll_t vdin_nac_queue_poll(struct file *file, poll_table *wait)"
s = edit(s, a, "static u64 arc_reader_generation = 1; /* protected by nac_fifo_lock */\n" + a)
a = "    return !kfifo_is_empty(&nac_frame_fifo) ? EPOLLIN | EPOLLRDNORM : 0;"
s = edit(s, "    poll_wait(file, &nac_frame_wait, wait);\n" + a, """    unsigned long flags;
    __poll_t result;
    poll_wait(file, &nac_frame_wait, wait);
    spin_lock_irqsave(&nac_fifo_lock, flags);
    if (!file->f_version)
        file->f_version = arc_reader_generation;
    result = file->f_version != arc_reader_generation ? EPOLLHUP :
             (!kfifo_is_empty(&nac_frame_fifo) ? EPOLLIN | EPOLLRDNORM : 0);
    spin_unlock_irqrestore(&nac_fifo_lock, flags);
    return result;""")
s = edit(s, "int vdin_nac_queue_pop(u64 id[4])", "int vdin_nac_queue_pop(struct file *file, u64 id[4])")
s = edit(s, "    if (!kfifo_out_spinlocked(&nac_frame_fifo, &item, 1, &nac_fifo_lock))\n        return -EAGAIN;", """    unsigned long flags;
    int rc = 0;
    spin_lock_irqsave(&nac_fifo_lock, flags);
    if (!file->f_version)
        file->f_version = arc_reader_generation;
    if (file->f_version != arc_reader_generation)
        rc = -ESHUTDOWN;
    else if (!kfifo_out(&nac_frame_fifo, &item, 1))
        rc = -EAGAIN;
    spin_unlock_irqrestore(&nac_fifo_lock, flags);
    if (rc)
        return rc;""")
a = '    pr_info("arc_retire epoch='
s = edit(s, a, """    spin_lock_irqsave(&nac_fifo_lock, flags);
    arc_reader_generation++;
    spin_unlock_irqrestore(&nac_fifo_lock, flags);
    wake_up_interruptible(&nac_frame_wait);
""" + a)
v = video.read_text()
v = edit(v, "bool (*owns_only)(void *, struct vframe_s *);\n\tvoid *owner;", "bool (*owns_only)(void *, struct vframe_s *);\n\tvoid *owner;\n\tbool released;")
v = edit(v, "void amvideo_arc_light_stop", "bool amvideo_arc_light_stop")
v = edit(v, "mutex_unlock(&arc_stop_lock);", "mutex_unlock(&arc_stop_lock);\n\treturn stop.released;")
v = edit(v, '\t\tpr_info("arc_display_stop held=', '\t\tstop->released = retired && returned == (single ? 1 : stop->count);\n\t\tpr_info("arc_display_stop held=')
r = edit(receiver.read_text(), "int vdin_nac_queue_pop(u64 id[4]);", "int vdin_nac_queue_pop(struct file *, u64 id[4]);")
r = edit(r, "rc = vdin_nac_queue_pop(id);", "rc = vdin_nac_queue_pop(file, id);")
if args.reset_stop:
    s = edit(s, "bool arc_last, arc_cleared", "bool arc_reset_drained, arc_last, arc_cleared")
    anchor = "static void arc_capture_quiet("
    s = edit(s, anchor, (here / "reset-stop.inc").read_text() + "\n" + anchor)
    anchor = "arc_wr_report(devp);"
    s = edit(s, anchor, anchor + "\n\tarc_t7_reset_stop(devp);")
    s = edit(s, "if (b->arc_last && b->arc_gpu", "if ((b->arc_last || b->arc_reset_drained) && b->arc_gpu")
drv.write_text(s)
video.write_text(v)
receiver.write_text(r)

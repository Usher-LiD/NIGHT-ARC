"""Add a versioned, by-value HDMI source record to the playback FIFO."""
from pathlib import Path
import argparse

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--dual-queue", action="store_true")
dual = parser.parse_args().dual_queue

vdin = Path("common_drivers/drivers/media/vin/tvin/vdin")
drv = vdin / "vdin_drv.c"
vf = vdin / "vdin_vf.h"
ctl_header = vdin / "vdin_ctl.h"
receiver = Path("common_drivers/drivers/media/nac_core/nac_core_receiver.c")

def replace(path, old, new):
    data = path.read_text()
    if data.count(old) != 1:
        raise ValueError((path, old))
    path.write_text(data.replace(old, new))

# Fill while this descriptor is private to the writer, before provider_vf_put.
# drm_if.addr points into shared device storage, so never pass that pointer.
replace(vf, "unsigned long phy_c_addr_bak;\n};",
        "unsigned long phy_c_addr_bak;\n\tu8 arc_hdmi_source[72];\n};")
if "u32 vdin_matrix_range_chk(" not in ctl_header.read_text():
    replace(ctl_header,"void vdin_set_drm_data(", "u32 vdin_matrix_range_chk(struct vdin_dev_s *devp);\nvoid vdin_set_drm_data(")
mark="\tvdin_set_drm_data(devp, curr_wr_vf);"
replace(drv,mark,mark+"""
	if (devp->vfp && curr_wr_vf->index < 10 &&
	    &devp->vfp->master[curr_wr_vf->index].vf == curr_wr_vf) {
		u8 *out = devp->vfp->master[curr_wr_vf->index].arc_hdmi_source;
		const struct tvin_sig_property_s *prop = &devp->prop;

		memset(out, 0, 72);
		if (IS_HDMI_SRC(devp->parm.port)) {
			if (devp->csc_idx != VDIN_MATRIX_NULL || prop->color_fmt_range != TVIN_FMT_RANGE_NULL)
				out[0] = 1 + vdin_matrix_range_chk(devp);
			out[1] = curr_wr_vf->ext_signal_type >> 8;
			out[2] = prop->color_fmt_range == TVIN_YUV_FULL ? 2 :
				 prop->color_fmt_range == TVIN_YUV_LIMIT ? 1 : 0;
			if (prop->hdr_info.hdr_state != HDR_STATE_NULL) {
				BUILD_BUG_ON(sizeof(prop->hdr_info.hdr_data.rawdata) < 30);
				memcpy(out + 4, prop->hdr_info.hdr_data.rawdata, 30);
			}
			if (prop->hdr10p_info.hdr10p_on) {
				BUILD_BUG_ON(sizeof(prop->hdr10p_info.hdr10p_data) != 32);
				memcpy(out + 36, &prop->hdr10p_info.hdr10p_data, 32);
			}
		}
	}""")
if dual:
    # This tree exposes CONFIG_AMLOGIC_MEDIA_ENHANCEMENT_VECM. The vendor
    # guard omits CONFIG_, so a receiver can identify HDR10+ while returning
    # an empty VSIF to every VDIN descriptor.
    rx = vdin.parent / "hdmirx/hdmi_rx_drv.c"
    for line in ("#include <linux/amlogic/media/amvecm/amvecm.h>",
                 "\trx_info.hdr10p_en = is_hdr10plus_enable();"):
        replace(rx, "#ifdef AMLOGIC_MEDIA_ENHANCEMENT_VECM\n" + line,
                "#if IS_REACHABLE(CONFIG_AMLOGIC_MEDIA_ENHANCEMENT_VECM)\n" + line)
    replace(drv,"u64 epoch, slot, seq, irq_ns; bool ll422; };",
            "u64 epoch, slot, seq, irq_ns; bool ll422; u8 source[72]; };")
    replace(drv,"id[3] = item.irq_ns;", "id[3] = item.irq_ns;\n    if (source) memcpy(source, item.source, sizeof(item.source));")
    replace(drv,"u64 ns, bool ll422)\n{\n    struct nac_frame_notice item = { epoch, slot, seq, ns, ll422 };",
            "u64 ns, bool ll422, const u8 *source)\n{\n    struct nac_frame_notice item = { epoch, slot, seq, ns, ll422 };\n    if (!ll422) memcpy(item.source, source, sizeof(item.source));")
    replace(drv,"s->seq, s->irq_ns, ll422))", "s->seq, s->irq_ns, ll422, v->arc_hdmi_source))")
else:
    replace(drv,"u64 epoch, slot, seq, irq_ns; };","u64 epoch, slot, seq, irq_ns; u8 source[72]; };")
    replace(drv,"memcpy(id, &item, sizeof(item));",
            "memcpy(id, &item, 4 * sizeof(*id));\n    if (source) memcpy(source, item.source, sizeof(item.source));")
    replace(drv,"vdin_nac_queue_push(u64 epoch, unsigned int slot, unsigned int seq, u64 ns)",
            "vdin_nac_queue_push(u64 epoch, unsigned int slot, unsigned int seq, u64 ns, const u8 *source)")
    replace(drv,"struct nac_frame_notice item = { epoch, slot, seq, ns };",
            "struct nac_frame_notice item = { epoch, slot, seq, ns };\n    memcpy(item.source, source, sizeof(item.source));")
    replace(drv,"vdin_nac_queue_push(fp->nac_hold.epoch, i, s->seq, s->irq_ns)",
            "vdin_nac_queue_push(fp->nac_hold.epoch, i, s->seq, s->irq_ns, v->arc_hdmi_source)")
replace(drv,"vdin_nac_queue_pop(struct file *file, u64 id[4])",
        "vdin_nac_queue_pop(struct file *file, u64 id[4], u8 *source)")
replace(receiver,"vdin_nac_queue_pop(struct file *, u64 id[4]);",
        "vdin_nac_queue_pop(struct file *, u64 id[4], u8 *source);")
replace(receiver,"if (cmd == _IOR('L', 0x77, u64[4])) {", """if (cmd == _IOR('L', 0x78, u64[13])) {
        struct { u64 id[4]; u8 source[72]; } frame;
        int rc;
        if (!capable(CAP_SYS_ADMIN)) return -EPERM;
        rc = vdin_nac_queue_pop(file, frame.id, frame.source);
        if (rc) return rc;
        return copy_to_user((void __user *)arg, &frame, sizeof(frame)) ? -EFAULT : 0;
    }
    if (cmd == _IOR('L', 0x77, u64[4])) {""")
replace(receiver,"vdin_nac_queue_pop(file, id);","vdin_nac_queue_pop(file, id, NULL);")

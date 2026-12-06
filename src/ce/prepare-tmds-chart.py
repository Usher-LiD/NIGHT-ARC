"""Install the temporary T7 chart probe only into the private kernel build overlay."""
from pathlib import Path
from shutil import copyfile
import sys

root = Path("common_drivers/drivers/media/vin/tvin")
hw = root / "hdmirx/hdmi_rx_hw.c"
wrapper = root / "hdmirx/hdmi_rx_wrapper.c"
dbg = root / "vdin/vdin_debug.c"
copyfile(Path(__file__).with_name("nac-tmds-chart.inc"), hw.with_name("nac-tmds-chart.inc"))


def once(path, old, new):
    data = path.read_text()
    if data.count(old) != 1:
        raise ValueError(f"{path}: unexpected anchor {old!r}")
    path.write_text(data.replace(old, new))


loop = sys.argv[1:] == ["--sdr12-loop"]
full_chroma = sys.argv[1:] == ["--ll444-afbce"]
if sys.argv[1:] and not (loop or full_chroma):
    raise ValueError("unknown capture fixture")
define = '#define NAC_LL444_AFBCE\n' if full_chroma else '#define NAC_SDR12_LOOP\n' if loop else ''
once(hw, "void rx_emp_hw_enable(bool enable)", define +
     '#include "nac-tmds-chart.inc"\n\n'
     "static void nac_vendor_emp_hw_enable(bool enable)")
once(hw, "void rx_emp_to_ddr_init(u8 port)", "static void nac_vendor_emp_to_ddr_init(u8 port)")
# Both original functions perform only MMIO and ordinary struct updates.
bridge = []
for name, argtype, arg in [("emp_hw_enable", "bool", "enable"), ("emp_to_ddr_init", "u8", "port")]:
    bridge.append(f"""void rx_{name}({argtype} {arg})
{{
	unsigned long flags;
	spin_lock_irqsave(&nac_emp_lock, flags);
	if (nac_emp_owned)
		WRITE_ONCE(nac_wire_invalid, true);
	else
		nac_vendor_{name}({arg});
	spin_unlock_irqrestore(&nac_emp_lock, flags);
}}
""")
once(hw, "void rx_emp1_to_ddr_init(u8 port)", "\n".join(bridge) + "\nvoid rx_emp1_to_ddr_init(u8 port)")
once(hw, "struct emp_info_s *emp_buf_p = NULL;\n\n\tif (rx[port].emp_vid_idx",
     "struct emp_info_s *emp_buf_p = NULL;\n\n\tif (READ_ONCE(nac_emp_owned))\n\t\treturn;"
     "\n\tif (rx[port].emp_vid_idx")
once(hw, "void rx_emp_lastpkt_done_irq(u8 port)\n{\n\tu32 data;",
     "void rx_emp_lastpkt_done_irq(u8 port)\n{\n\tu32 data;\n\n\tif (nac_wire_terminal(port))\n\t\treturn;")
once(wrapper, "reisr:hdmirx_top_intr_stat = ",
     "reisr: nac_wire_check_irq(port);\n\thdmirx_top_intr_stat = ")
once(wrapper, '#include "hdmi_rx_hw.h"', '#include "hdmi_rx_hw.h"\nextern void nac_wire_check_irq(u8 p);')
if loop:
    composer = root.parent.parent / "video_processor/video_composer/video_composer.c"
    once(composer, "#define NAC_SDR12_STATIC", """static unsigned long nac_sdr12_submit_time;
bool nac_sdr12_recent_fixture(void);
bool nac_sdr12_recent_fixture(void)
{
    unsigned long t = READ_ONCE(nac_sdr12_submit_time);
    return t && time_before(jiffies, t + 2 * HZ);
}
#define NAC_SDR12_STATIC""")
    once(composer, 'pr_info_ratelimited("nac_sdr12_static:',
         'WRITE_ONCE(nac_sdr12_submit_time, jiffies);\n                pr_info_ratelimited("nac_sdr12_static:')
    anchor = 'DEFINE_SHOW_VDIN(seq_file_vdin_state);'
    once(dbg, anchor, anchor + '\nextern const struct file_operations nac_wire_fops;')
    anchor = '{"state", S_IFREG | 0644, &seq_file_vdin_state_fops},'
    once(dbg, anchor, anchor + '\n\t{"nac_sdr12_tmds", 0400, &nac_wire_fops},')
elif full_chroma:
    # Only the explicitly armed bench path should override the vendor's
    # nonstandard-DV fallback to 422. Keep the vendor's encoder and allocation
    # bit depth together, including its 4K combination-mode restrictions.
    ctl = root / "vdin/vdin_ctl.c"
    marker = "\tdevp->format_convert = format_convert;\n\tif (vdin_is_convert_to_422(format_convert))"
    once(ctl, marker, """\tif (manual_md && devp->index == 0 && IS_HDMI_SRC(port) &&
\t    devp->prop.dest_cfmt == TVIN_YUV444 && devp->prop.color_format == TVIN_YUV444 &&
\t    devp->fmt_info_p->h_active == 3840 && devp->fmt_info_p->v_active == 2160 &&
\t    devp->prop.fps == 24 && !devp->prop.hdcp_sts &&
\t    !devp->mem_protected && !devp->secure_en)
\t\tformat_convert = VDIN_FORMAT_CONVERT_YUV_YUV444;
""" + marker)
    copyfile(Path(__file__).with_name("nac-afbce-frozen.inc"), dbg.with_name("nac-afbce-frozen.inc"))
    anchor = 'DEFINE_SHOW_VDIN(seq_file_vdin_state);'
    once(dbg, anchor, anchor + '\nextern const struct file_operations nac_wire_fops;\n#include "nac-afbce-frozen.inc"')
    anchor = '{"state", S_IFREG | 0644, &seq_file_vdin_state_fops},'
    once(dbg, anchor, anchor + '\n\t{"nac_ll444_tmds", 0400, &nac_wire_fops},'
         '\n\t{"nac_afbce_frozen", 0400, &nac_frozen_fops},')
else:
    once(dbg, '#include "nac-ll422-snapshot.inc"', '#include "nac-ll422-snapshot.inc"\n'
         "extern const struct file_operations nac_wire_fops;")
    once(dbg, '{"nac_ll422_chart", 0400, &nac_chart_fops},',
         '{"nac_ll422_chart", 0400, &nac_chart_fops},\n\t{"nac_ll422_tmds", 0400, &nac_wire_fops},')

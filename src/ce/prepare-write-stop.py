"""Add read-only stop telemetry to the external-pool T7 build."""
from pathlib import Path

path = Path("common_drivers/drivers/media/vin/tvin/vdin/vdin_drv.c")
source = path.read_text()


def insert(before, addition):
    global source
    if source.count(before) != 1:
        raise ValueError(before)
    source = source.replace(before, addition + before)


insert("static void vdin_nac_sample_stop(", """
/* Keep only the last observations. Never print in the active write path. */
struct arc_wr_sample {
    u64 ns, epoch;
    const char *stage;
    u32 seq, slot, addr, mif, req, arb, gate;
};
static DEFINE_SPINLOCK(arc_wr_lock);
static struct arc_wr_sample arc_wr_ring[32];
static unsigned int arc_wr_head, arc_wr_used;

static void arc_wr_sample(struct vdin_dev_s *d, const char *stage, u32 slot)
{
    struct arc_wr_sample s;
    unsigned long flags;
    if (!d->nac_ext_pool || d->index || !d->dtdata ||
        d->dtdata->hw_ver != VDIN_HW_T7 || d->double_wr || d->afbce_mode)
        return;
    spin_lock_irqsave(&arc_wr_lock, flags);
    s.ns = ktime_get_ns();
    s.epoch = d->nac_ext_pool->epoch;
    s.stage = stage;
    s.slot = slot;
    s.seq = d->stats.wr_done_irq_cnt;
    s.addr = rd(d->addr_offset, VDIN_WR_BADDR_LUMA);
    s.mif = rd(d->addr_offset, VDIN_RO_WRMIF_STATUS);
    s.req = rd(d->addr_offset, VDIN_WR_CTRL);
    s.arb = rd(0, VPU_ARB_DBG_STAT_L1C2);
    /* T7 vpu_wrarb_vpu0_t7: VDIN_WR is bit 0 of L2C1. */
    s.gate = rd(0, 0x27a3);
    arc_wr_ring[arc_wr_head++ % ARRAY_SIZE(arc_wr_ring)] = s;
    if (arc_wr_used < ARRAY_SIZE(arc_wr_ring))
        arc_wr_used++;
    spin_unlock_irqrestore(&arc_wr_lock, flags);
}

static void arc_wr_report(struct vdin_dev_s *d)
{
    unsigned int n, used, head;
    unsigned long flags;
    if (!d->nac_ext_pool || d->index)
        return;
    spin_lock_irqsave(&arc_wr_lock, flags);
    used = arc_wr_used;
    head = arc_wr_head;
    spin_unlock_irqrestore(&arc_wr_lock, flags);
    /* Both VDIN IRQs are synchronously disabled at this STOP site. */
    for (n = 0; n < used; n++) {
        struct arc_wr_sample s = arc_wr_ring[(head-used+n) % ARRAY_SIZE(arc_wr_ring)];
        if (s.epoch == d->nac_ext_pool->epoch)
            pr_info("arc_wr epoch=%llu ns=%llu stage=%s seq=%u requested_slot=%u base16=%#x mif=%#x req=%u arb=%#x gate_l2c1=%#x\\n",
                    s.epoch, s.ns, s.stage, s.seq, s.slot, s.addr, s.mif,
                    (s.req >> WR_REQ_EN_BIT) & 1, s.arb, s.gate);
    }
}

""")
anchor = "fp->nac_hold.burst[i].requested_ns = ktime_get_ns();"
insert(anchor, 'arc_wr_sample(devp, "request", i);\n        ')
anchor = "sts = vdin_write_done_check(devp->addr_offset, devp);"
insert("    " + anchor + "\n    if (sample)", '    arc_wr_sample(devp, "irq_entry", ~0U);\n')
checked = anchor + "\n    if (sample)"
source = source.replace(checked, anchor + """
    if (sample && sts && !devp->debug.pause_mif_dec && !devp->debug.pause_afbce_dec &&
        !devp->pause_dec && !devp->msct_top.sct_pause_dec)
        arc_wr_sample(devp, "irq_checked", ~0U);
    if (sample)""")
insert("static void vdin_nac_sample_stop(", Path(__file__).with_name("wait-last-write.inc").read_text() + "\n")
stop = source.index("void vdin_stop_dec(struct vdin_dev_s *devp)\n{")
irq_off = source.index("if (devp->wr_done_irq > 0)\n\t\tdisable_irq(devp->wr_done_irq);", stop)
assert source.index("disable_irq(devp->irq);", stop) < irq_off < source.index("vdin_pause_hw_write(devp, 0);", stop)
source = source[:irq_off] + "arc_wait_last_write(devp);\n\t" + source[irq_off:]
for stage in ("before_pause", "after_pause", "before_hw_close"):
    insert('vdin_nac_sample_stop(devp, "' + stage + '");',
           'arc_wr_sample(devp, "' + stage + '", ~0U);\n\t')
anchor = 'vdin_nac_sample_stop(devp, "before_hw_close");'
source = source.replace(anchor, anchor + '\n\tarc_wr_report(devp);')
path.write_text(source)

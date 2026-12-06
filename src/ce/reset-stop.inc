/* T7, linear VDIN0 only. The frame may be incomplete. Keep its allocation
 * pinned during reset and leave downstream gates open while draining. */
static bool arc_t7_path_idle(void)
{
    u32 local = rd(0, 0x12c4), l2 = rd(0, 0x27a1), axi = rd(0, 0x27ad);
    u32 rdma = rd(0, 0x1115), fifo = rd(0, 0x1116);

    return !(local & BIT(2)) && !(l2 & GENMASK(3, 2)) &&
           axi != ~0U && (axi & GENMASK(18, 16)) == GENMASK(18, 16) &&
           !(rdma & (GENMASK(22, 14) | GENMASK(7, 0))) &&
           !(fifo & (GENMASK(29, 24) | GENMASK(21, 16)));
}

static bool arc_t7_drain(void)
{
    unsigned long limit = jiffies + msecs_to_jiffies(50);
    do {
        if (arc_t7_path_idle() && arc_dmc_idle() && arc_t7_path_idle())
            return true;
        usleep_range(150, 300);
    } while (time_before(jiffies, limit));
    return false;
}

static bool arc_t7_reset_pulse(unsigned int bit)
{
    bool asserted;
    wr_bits(0, VDIN_TOP_MISC, 1, bit, 1);
    asserted = rd_bits(0, VDIN_TOP_MISC, bit, 1);
    udelay(2);
    wr_bits(0, VDIN_TOP_MISC, 0, bit, 1);
    return !rd_bits(0, VDIN_TOP_MISC, bit, 1) && asserted;
}

static void arc_t7_reset_stop(struct vdin_dev_s *d)
{
    struct vdin_nac_binding *b = d->nac_binding;
    const struct vdin_nac_ext_pool *p = d->nac_ext_pool;
    u32 base, after, offset = d->addr_offset;
    unsigned int i;
    const char *stage = "pre-drain";

    if (!p || !b || !b->arc_cleared || !READ_ONCE(arc_config_closed) ||
        b->arc_last || !b->stop_entered || d->index || !d->dtdata ||
        d->dtdata->hw_ver != VDIN_HW_T7 || d->double_wr || d->afbce_mode ||
        !(d->flags & VDIN_FLAG_DEC_STARTED) || d->work_mode != VDIN_WORK_MD_NORMAL)
        return;
    base = rd(offset, VDIN_WR_BADDR_LUMA);
    for (i = 0; i < p->num_slots; i++)
        if (base && ((u64)base << 4) == p->slots[i].mif_paddr)
            break;
    if (i == p->num_slots)
        return;
    /* Both IRQs have been disabled synchronously and STOP paused the MIF. */
    wr_bits(offset, VDIN_COM_CTRL0, 0, VDIN_COMMON_INPUT_EN_BIT, VDIN_COMMON_INPUT_EN_WID);
    wr_bits(offset, VDIN_COM_CTRL0, 0, VDIN_SEL_BIT, VDIN_SEL_WID);
    if (rd_bits(offset, VDIN_COM_CTRL0, VDIN_SEL_BIT, VDIN_SEL_WID) ||
        rd_bits(offset, VDIN_COM_CTRL0, VDIN_COMMON_INPUT_EN_BIT, VDIN_COMMON_INPUT_EN_WID) ||
        rd_bits(offset, VDIN_WR_CTRL, WR_REQ_EN_BIT, WR_REQ_EN_WID) ||
        !(rd(0, ARC_T7_WRARB_REQEN) & 1) ||
        (rd(0, VDIN_TOP_MISC) & (BIT(26) | BIT(29))) || !arc_t7_drain())
        goto out;
    /* Same two reset domains and order as vdin_sw_reset() at native START.
     * Require the MIF itself to lose its programmed pool base. No software
     * zero-write here: that would conceal a reset that didn't take effect. */
    stage = "core-reset";
    if (!arc_t7_reset_pulse(26))
        goto out;
    stage = "mif-reset";
    if (!arc_t7_reset_pulse(29))
        goto out;
    stage = "post-drain";
    if (rd(offset, VDIN_WR_BADDR_LUMA) || rd(offset, VDIN_WR_BADDR_CHROMA) ||
        rd_bits(offset, VDIN_COM_CTRL0, VDIN_SEL_BIT, VDIN_SEL_WID) ||
        rd_bits(offset, VDIN_WR_CTRL, WR_REQ_EN_BIT, WR_REQ_EN_WID) ||
        !arc_t7_drain())
        goto out;
    stage = "reset-drained";
    b->arc_reset_drained = !rd(offset, VDIN_WR_BADDR_LUMA) &&
        !rd(offset, VDIN_WR_BADDR_CHROMA) &&
        !rd_bits(offset, VDIN_WR_CTRL, WR_REQ_EN_BIT, WR_REQ_EN_WID);
out:
    after = rd(offset, VDIN_WR_BADDR_LUMA);
    pr_info("arc_reset_stop epoch=%llu slot=%u stage=%s base16=%#x after=%#x reset_drained=%d\n",
            p->epoch, i, stage, base, after, b->arc_reset_drained);
}

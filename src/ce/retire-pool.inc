/* Both DMC banks and the T7 status signature must match the Cube resources.
 * Only sample once the VDIN source has been shut down. Require two successive
 * pairs of idle samples and keep the VDIN arbiter gate closed throughout. */
static bool arc_dmc_idle(void)
{
    struct device_node *node;
    struct resource r;
    void __iomem *reg[2] = { NULL, NULL };
    const u32 idle = 0x0f0000ff;
    unsigned long deadline;
    unsigned int i, streak = 0;

    node = of_find_compatible_node(NULL, NULL, "amlogic,ddr-bandwidth-t7");
    if (!node)
        return false;
    for (i = 0; i < ARRAY_SIZE(reg); i++) {
        if (of_address_to_resource(node, i, &r) ||
            r.start != (i ? 0xfe034000ULL : 0xfe036000ULL) ||
            resource_size(&r) < 0x2f4)
            goto out;
        reg[i] = ioremap(r.start + 0xbc * 4, sizeof(u32));
        if (!reg[i])
            goto out;
    }
    deadline = jiffies + msecs_to_jiffies(30);
    do {
        u32 a = readl(reg[0]), b = readl(reg[1]);
        if (a != ~0U && b != ~0U && (a & idle) == idle && (b & idle) == idle)
            streak++;
        else
            streak = 0;
        if (streak == 2)
            break;
        usleep_range(100, 300);
    } while (time_before(jiffies, deadline));
out:
    for (i = 0; i < ARRAY_SIZE(reg); i++)
        if (reg[i])
            iounmap(reg[i]);
    of_node_put(node);
    return streak == 2;
}

static void arc_capture_quiet(struct vdin_dev_s *d)
{
    struct vdin_nac_binding *b = d->nac_binding;
    struct vf_pool *fp = d->vfp;
    unsigned long flags;
    unsigned int i;
    bool gpu;

    if (!b || !b->arc_cleared || !fp)
        return;
    spin_lock_irqsave(&fp->wr_lock, flags);
    gpu = fp->nac_hold.epoch == b->view.epoch && fp->nac_hold.retained &&
          !fp->nac_hold.live_claimed && !fp->nac_hold.outstanding;
    for (i = 0; i < ARRAY_SIZE(fp->nac_hold.burst); i++)
        if (fp->nac_hold.burst[i].claimed ||
            (fp->nac_hold.burst[i].leased && !fp->nac_hold.burst[i].gpu_done))
            gpu = false;
    spin_unlock_irqrestore(&fp->wr_lock, flags);
    spin_lock_irqsave(&nac_fifo_lock, flags);
    b->arc_gpu = gpu && kfifo_is_empty(&nac_frame_fifo);
    spin_unlock_irqrestore(&nac_fifo_lock, flags);
    b->arc_mif = !rd_bits(d->addr_offset, VDIN_WR_CTRL, WR_REQ_EN_BIT, WR_REQ_EN_WID);
}

static void arc_finish_stop(struct vdin_dev_s *d)
{
    struct vdin_nac_binding *b = d->nac_binding;
    unsigned long flags;
    bool refs;

    if (!b || !b->arc_cleared)
        return;
    spin_lock_irqsave(&d->nac_bridge_lock, flags);
    refs = !d->nac_bridge_held_mask && d->nac_bridge_balanced_put_count &&
           d->nac_bridge_balanced_put_count == d->nac_bridge_lease_get_count &&
           !d->nac_bridge_mismatched_put_count;
    spin_unlock_irqrestore(&d->nac_bridge_lock, flags);
    if (b->arc_last && b->arc_gpu && b->arc_mif && b->arc_display && refs &&
        READ_ONCE(arc_config_closed) && (rd(0, ARC_T7_WRARB_REQEN) & 1) &&
        arc_dmc_idle()) {
        /* The VDIN block is already off; do not trap unfinished traffic by
         * closing its request gate before the first independent drain check. */
        vpu_vcbus_setb(ARC_T7_WRARB_REQEN, 0, 0, 1);
        arc_gate_owned = true;
        b->arc_retired = !(rd(0, ARC_T7_WRARB_REQEN) & 1) && arc_dmc_idle() &&
                         !(rd(0, ARC_T7_WRARB_REQEN) & 1);
    }
    pr_info("arc_retire epoch=%llu last=%d rdma=%d gpu=%d mif=%d display=%d refs=%d retired=%d\n",
            b->view.epoch, b->arc_last, b->arc_cleared, b->arc_gpu, b->arc_mif,
            b->arc_display, refs, b->arc_retired);
}

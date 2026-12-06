/* T7 VDIN0 only. fe_lock serializes start and STOP. The IRQ-side lock also
 * covers the actual rdma_config(), so sealing waits for an admitted call. */
#define ARC_T7_WRARB_REQEN 0x27a3
extern void vpu_vcbus_setb(unsigned int reg, unsigned int value,
                           unsigned int start, unsigned int len);
static DEFINE_SPINLOCK(arc_config_lock);
static bool arc_config_closed, arc_gate_owned;

static int arc_submit_config(struct vdin_dev_s *d, u32 trigger)
{
    unsigned long flags;
    int rc;

    if (d->index != 0)
        return rdma_config(d->rdma_handle, trigger);
    spin_lock_irqsave(&arc_config_lock, flags);
    rc = arc_config_closed ? -ESHUTDOWN : rdma_config(d->rdma_handle, trigger);
    spin_unlock_irqrestore(&arc_config_lock, flags);
    return rc;
}

static void arc_seal_config(struct vdin_dev_s *d)
{
    unsigned long flags;
    struct vdin_nac_binding *b = d->nac_binding;

    if (!b || !b->stop_entered || d->index || !d->dtdata ||
        d->dtdata->hw_ver != VDIN_HW_T7 || !d->nac_session_file)
        return;
    spin_lock_irqsave(&arc_config_lock, flags);
    arc_config_closed = true;
    spin_unlock_irqrestore(&arc_config_lock, flags);
    b->arc_cleared = d->rdma_handle > 0 && rdma_clear(d->rdma_handle) == 0;
}

/* Called only after the next native start has programmed its own first frame. */
static void arc_open_config(struct vdin_dev_s *d)
{
    unsigned long flags;

    if (d->index || !READ_ONCE(arc_config_closed))
        return;
    if (arc_gate_owned) {
        vpu_vcbus_setb(ARC_T7_WRARB_REQEN, 1, 0, 1);
        arc_gate_owned = false;
    }
    spin_lock_irqsave(&arc_config_lock, flags);
    arc_config_closed = false;
    spin_unlock_irqrestore(&arc_config_lock, flags);
}

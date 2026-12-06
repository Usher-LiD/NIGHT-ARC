/* Only used by the Cube route-recovery candidate. SPI 210 is dedicated
 * to VDIN0 VSYNC; the write-completion IRQ has a separate GIC line. */
static DEFINE_SPINLOCK(nac_native_vsync_lock);
static int nac_native_irq = -1;
static int nac_masked_irq = -1;
static unsigned long nac_window_start;
static unsigned int nac_window_edges;
static bool nac_hdr_vsync;

static void nac_resume_vsync(struct work_struct *work)
{
    unsigned long flags;
    int irq;

    spin_lock_irqsave(&nac_native_vsync_lock, flags);
    irq = nac_masked_irq;
    nac_masked_irq = -1;
    nac_window_edges = 0;
    spin_unlock_irqrestore(&nac_native_vsync_lock, flags);
    if (irq >= 0)
        enable_irq(irq);
}
static DECLARE_DELAYED_WORK(nac_resume_native_vsync, nac_resume_vsync);

static void nac_native_vsync_start(struct vdin_dev_s *devp, bool guard_hdr)
{
    unsigned long flags;
    struct irq_data *data = irq_get_irq_data(devp->irq);
    const struct vdin_nac_ext_pool *pool = devp->nac_ext_pool;

    if (devp->index || !is_meson_t7_cpu() || devp->parm.port != TVIN_PORT_HDMI0 ||
        (pool && (!guard_hdr || pool->stride_bytes != NAC_AMLY422_STRIDE)) ||
        !data || irqd_to_hwirq(data) != 242)
        return;
    spin_lock_irqsave(&nac_native_vsync_lock, flags);
    nac_window_edges = 0;
    nac_window_start = jiffies;
    nac_hdr_vsync = !!pool;
    WRITE_ONCE(nac_native_irq, devp->irq);
    spin_unlock_irqrestore(&nac_native_vsync_lock, flags);
}

static void nac_native_vsync_stop(struct vdin_dev_s *devp)
{
    unsigned long flags;

    if (devp->index || READ_ONCE(nac_native_irq) != devp->irq)
        return;
    spin_lock_irqsave(&nac_native_vsync_lock, flags);
    WRITE_ONCE(nac_native_irq, -1);
    spin_unlock_irqrestore(&nac_native_vsync_lock, flags);
    cancel_delayed_work_sync(&nac_resume_native_vsync);
    /* Balance only our disable, even when the vendor stop owns another one. */
    nac_resume_vsync(NULL);
}

static bool nac_native_vsync_flood(int irq)
{
    unsigned long flags, now = jiffies;
    bool held = false;
    bool hdr = false;

    if (READ_ONCE(nac_native_irq) != irq)
        return false;
    spin_lock_irqsave(&nac_native_vsync_lock, flags);
    if (nac_native_irq == irq) {
        if (time_after_eq(now, nac_window_start + msecs_to_jiffies(4))) {
            nac_window_start = now;
            nac_window_edges = 0;
        }
        /* 16 edges in 4 ms cannot be an HDMI video refresh sequence. */
        if (++nac_window_edges >= 16 && nac_masked_irq < 0) {
            disable_irq_nosync(irq);
            nac_masked_irq = irq;
            hdr = nac_hdr_vsync;
            schedule_delayed_work(&nac_resume_native_vsync, msecs_to_jiffies(hdr ? 8 : 32));
            held = true;
        }
    }
    spin_unlock_irqrestore(&nac_native_vsync_lock, flags);
    if (held && hdr)
        pr_info_ratelimited("nac_hdr_vsync: paused noisy capture VSYNC irq=%d for 8 ms\n", irq);
    else if (held)
        pr_warn_ratelimited("nac_native_vsync: paused noisy HDMI VSYNC irq=%d for 32 ms\n", irq);
    return held;
}

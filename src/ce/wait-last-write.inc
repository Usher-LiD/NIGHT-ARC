/* Main frame IRQ is synchronously disabled. Leave the ordinary completion
 * ISR running briefly so a previously submitted RDMA address can latch.
 * This is an observation window, never a memory-release predicate. */
static void arc_wait_last_write(struct vdin_dev_s *d)
{
    const struct vdin_nac_ext_pool *pool = d->nac_ext_pool;
    unsigned int n, slot = ~0U, matched = 0;
    u32 expected, cursor;
    unsigned long flags, deadline;
    u64 started;

    if (!pool || d->index || !d->dtdata || d->dtdata->hw_ver != VDIN_HW_T7 ||
        d->wr_done_irq <= 0 || d->double_wr || d->afbce_mode ||
        !(d->flags & VDIN_FLAG_DEC_STARTED) || d->work_mode != VDIN_WORK_MD_NORMAL)
        return;
    spin_lock_irqsave(&arc_wr_lock, flags);
    cursor = arc_wr_head;
    for (n = 0; n < arc_wr_used; n++) {
        const struct arc_wr_sample *s = &arc_wr_ring[(cursor-1-n) % ARRAY_SIZE(arc_wr_ring)];
        if (s->epoch == pool->epoch && !strcmp(s->stage, "request")) {
            slot = s->slot;
            break;
        }
    }
    started = ktime_get_ns();
    spin_unlock_irqrestore(&arc_wr_lock, flags);
    if (slot >= pool->num_slots)
        return;
    expected = pool->slots[slot].mif_paddr >> 4;
    deadline = jiffies + msecs_to_jiffies(125);
    arc_wr_sample(d, "main_irq_off", slot);
    do {
        spin_lock_irqsave(&arc_wr_lock, flags);
        if (arc_wr_head - cursor > ARRAY_SIZE(arc_wr_ring)) {
            spin_unlock_irqrestore(&arc_wr_lock, flags);
            break;
        }
        while (cursor != arc_wr_head) {
            const struct arc_wr_sample *s = &arc_wr_ring[cursor++ % ARRAY_SIZE(arc_wr_ring)];
            if (s->epoch != pool->epoch || s->ns < started || strcmp(s->stage, "irq_checked"))
                continue;
            if (s->addr == expected && (s->mif & BIT(WRITE_DONE_BIT)))
                matched++;
            else
                matched = 0;
        }
        spin_unlock_irqrestore(&arc_wr_lock, flags);
        if (matched >= 2)
            break;
        usleep_range(300, 600);
    } while (time_before(jiffies, deadline));
    arc_wr_sample(d, "end_wait", slot);
    pr_info("arc_wait epoch=%llu slot=%u expected16=%#x checked=%u elapsed_us=%llu\n",
            pool->epoch, slot, expected, matched, (ktime_get_ns()-started)/1000);
}

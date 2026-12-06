/* Included in video.c, where the native VD1 receiver owns these references. */
struct arc_display_stop {
	struct vframe_provider_s *provider;
	struct vframe_s **frames;
	unsigned int count;
	bool (*owns_only)(void *, struct vframe_s *);
	void *owner;
};

static DEFINE_MUTEX(arc_stop_lock);
static struct task_struct *arc_stop_task;
static struct arc_display_stop *arc_stop;

void amvideo_arc_light_stop(struct vframe_provider_s *provider,
			    struct vframe_s **frames, unsigned int count,
			    bool (*owns_only)(void *, struct vframe_s *), void *owner)
{
	struct arc_display_stop stop = { provider, frames, count, owns_only, owner };

	mutex_lock(&arc_stop_lock);
	arc_stop = &stop;
	WRITE_ONCE(arc_stop_task, current);
	vf_light_unreg_provider(provider);
	WRITE_ONCE(arc_stop_task, NULL);
	arc_stop = NULL;
	mutex_unlock(&arc_stop_lock);
}

#ifdef CONFIG_AMLOGIC_MEDIA_VSYNC_RDMA
/* The held set must match the receiver one-for-one. RDMA's current pointer
 * aliases current; it does not own another GET. Called under the video lock. */
static bool arc_matches_receiver(struct arc_display_stop *stop)
{
	unsigned int i, j, hits, pending = 0;

	if (!stop->count || stop->count > DISPBUF_TO_PUT_MAX + 1 ||
	    dispbuf_to_put_num[0] + 1 != stop->count ||
	    !cur_dispbuf[0] || cur_dispbuf[0] == &vf_local[0] ||
	    cur_rdma_buf[0] != cur_dispbuf[0] ||
	    vd_layer[0].dispbuf_mapping != &cur_dispbuf[0] ||
	    vd_layer[1].dispbuf_mapping == &cur_dispbuf[0] ||
	    vd_layer[2].dispbuf_mapping == &cur_dispbuf[0])
		return false;
	for (j = 0; j < DISPBUF_TO_PUT_MAX; j++)
		pending += !!dispbuf_to_put[0][j];
	if (pending + 1 != stop->count)
		return false;
	for (i = 0; i < stop->count; i++) {
		if (!stop->frames[i])
			return false;
		for (j = 0; j < i; j++)
			if (stop->frames[i] == stop->frames[j])
				return false;
		hits = stop->frames[i] == cur_dispbuf[0];
		for (j = 0; j < DISPBUF_TO_PUT_MAX; j++)
			hits += dispbuf_to_put[0][j] == stop->frames[i];
		if (hits != 1)
			return false;
	}
	return true;
}

static bool arc_vd1_off(void)
{
	return !READ_VCBUS_REG(vd_layer[0].vd_mif_reg.vd_if0_gen_reg) &&
	       !READ_VCBUS_REG(vd_layer[0].vd_afbc_reg.afbc_enable);
}

/* Pending frames can be PUT by the normal VSYNC path during layer-off.
 * Accept the single remaining current GET only with both ledgers agreeing. */
static bool arc_only_current(struct arc_display_stop *stop, struct vframe_s *before)
{
	unsigned int i;

	if (!before || before != cur_dispbuf[0] || before == &vf_local[0] ||
	    (cur_rdma_buf[0] && cur_rdma_buf[0] != before) ||
	    dispbuf_to_put_num[0] || vd_layer[1].dispbuf_mapping == &cur_dispbuf[0] ||
	    vd_layer[2].dispbuf_mapping == &cur_dispbuf[0])
		return false;
	for (i = 0; i < DISPBUF_TO_PUT_MAX; i++)
		if (dispbuf_to_put[0][i])
			return false;
	for (i = 0; i < stop->count; i++)
		if (stop->frames[i] == before)
			return stop->owns_only(stop->owner, before);
	return false;
}

static bool arc_stop_display(struct arc_display_stop *stop)
{
	unsigned long flags, deadline, edge;
	bool match;

	if (vf_get_provider(RECEIVER_NAME) != stop->provider)
		return false;
	spin_lock_irqsave(&lock, flags);
	match = arc_matches_receiver(stop);
	spin_unlock_irqrestore(&lock, flags);
	if (!match)
		return false;
	safe_switch_videolayer(0, false, false);
	deadline = jiffies + msecs_to_jiffies(200);
	edge = READ_ONCE(lowlatency_vsync_count);
	do {
		if (!arc_vd1_off())
			edge = READ_ONCE(lowlatency_vsync_count);
		else if (READ_ONCE(lowlatency_vsync_count) - edge >= 2)
			return true;
		usleep_range(1000, 2000);
	} while (time_before(jiffies, deadline));
	return false;
}
#endif

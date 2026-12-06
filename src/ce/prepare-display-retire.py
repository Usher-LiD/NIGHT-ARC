"""Install the opt-in T7 external-pool display retirement candidate in a build overlay."""
from pathlib import Path

media = Path("common_drivers/drivers/media")
vdin = media / "vin/tvin/vdin/vdin_drv.c"
video = media / "video_sink/video.c"


def once(source, before, after):
    if source.count(before) != 1:
        raise ValueError("unexpected source at " + before[:100])
    return source.replace(before, after)


source = video.read_text()
start = source.index("static void video_vf_light_unreg_provider(int need_keep_frame)\n{")
end = source.index("static int video_receiver_event_fun", start)
body = source[start:end]
body = once(body, "int i;", """int i;
	struct arc_display_stop *stop = NULL;
	struct vframe_s *last = NULL;
	bool single = false;
	bool retired = false;""")
anchor = "	spin_lock_irqsave(&lock, flags);"
body = once(body, anchor, """#ifdef CONFIG_AMLOGIC_MEDIA_VSYNC_RDMA
	if (!need_keep_frame && READ_ONCE(arc_stop_task) == current) {
		stop = arc_stop;
		last = READ_ONCE(cur_dispbuf[0]);
		retired = arc_stop_display(stop);
	}
#endif
""" + anchor)
anchor = "	dispbuf_to_put_num[0] = 0;"
body = once(body, anchor, """	if (retired && arc_vd1_off()) {
		single = arc_only_current(stop, last);
		retired = single || arc_matches_receiver(stop);
	} else {
		retired = false;
	}
	if (retired)
		cur_dispbuf[0] = NULL;
""" + anchor)
anchor = "	if (need_keep_frame) {"
body = once(body, anchor, """#ifdef CONFIG_AMLOGIC_MEDIA_VSYNC_RDMA
	if (stop) {
		unsigned int returned = 0;

		if (retired && vf_get_provider(RECEIVER_NAME) == stop->provider) {
			if (single)
				returned = !amvideo_vf_put(last);
			else
				for (i = 0; i < stop->count; i++)
					if (!amvideo_vf_put(stop->frames[i]))
						returned++;
		}
		pr_info("arc_display_stop held=%u verified=%d returned=%u\\n",
			stop->count, retired, returned);
	}
#endif
""" + anchor)
source = source[:start] + Path(__file__).with_name("amvideo-stop.inc").read_text() + "\n" + body + source[end:]
driver = vdin.read_text()
declaration = "static void vdin_nac_provider_unreg(struct vdin_dev_s *devp,"
offset = driver.index(declaration)
driver = (driver[:offset] + "static void vdin_arc_stop_normal_provider(struct vdin_dev_s *devp);\n"
          + driver[offset:])
anchor = "/*register provider & notify receiver */"
driver = once(driver, anchor, """extern void amvideo_arc_light_stop(struct vframe_provider_s *provider,
                                  struct vframe_s **frames, unsigned int count,
                                  bool (*owns_only)(void *, struct vframe_s *), void *owner);

static bool vdin_arc_owns_only(void *owner, struct vframe_s *vf)
{
    struct vdin_dev_s *devp = owner;
    const struct vdin_nac_ext_pool *pool = devp->nac_ext_pool;
    unsigned int i = vf->index;
    unsigned long flags;
    bool match;

    if (!pool || i >= pool->num_slots || i >= VDIN_CANVAS_MAX_CNT)
        return false;
    spin_lock_irqsave(&devp->nac_bridge_lock, flags);
    match = devp->nac_bridge_held_mask == BIT(i) &&
        devp->nac_vfe[i].vfe && &devp->nac_vfe[i].vfe->vf == vf &&
        devp->nac_bridge_held_desc[i].epoch == pool->epoch &&
        devp->nac_bridge_held_desc[i].slot_id == i &&
        devp->nac_bridge_held_desc[i].allocation_id == pool->slots[i].allocation_id &&
        devp->nac_bridge_held_desc[i].generation == pool->slots[i].generation &&
        devp->nac_bridge_held_desc[i].mif_paddr == (u64)vf->canvas0_config[0].phy_addr;
    spin_unlock_irqrestore(&devp->nac_bridge_lock, flags);
    return match;
}

static void vdin_arc_stop_normal_provider(struct vdin_dev_s *devp)
{
    struct vframe_s *frames[VDIN_CANVAS_MAX_CNT];
    unsigned long flags, held;
    unsigned int i, count = 0;
    const struct vdin_nac_ext_pool *pool = devp->nac_ext_pool;

    if (devp->index || !devp->dtdata || devp->dtdata->hw_ver != VDIN_HW_T7 ||
        !pool || !devp->nac_binding || !devp->nac_binding->stop_entered)
        goto ordinary;
    spin_lock_irqsave(&devp->nac_bridge_lock, flags);
    held = devp->nac_bridge_held_mask;
    for (i = 0; i < pool->num_slots && i < ARRAY_SIZE(frames); i++) {
        if (!(held & BIT(i)))
            continue;
        if (!devp->nac_vfe[i].vfe || devp->nac_vfe[i].epoch != pool->epoch ||
            devp->nac_bridge_held_desc[i].epoch != pool->epoch ||
            devp->nac_bridge_held_desc[i].slot_id != i ||
            devp->nac_bridge_held_desc[i].generation != pool->slots[i].generation ||
            devp->nac_bridge_held_desc[i].allocation_id != pool->slots[i].allocation_id)
            break;
        frames[count++] = &devp->nac_vfe[i].vfe->vf;
        held &= ~BIT(i);
    }
    spin_unlock_irqrestore(&devp->nac_bridge_lock, flags);
    if (!count || held)
        goto ordinary;
    amvideo_arc_light_stop(&devp->vf_provider, frames, count, vdin_arc_owns_only, devp);
    vf_unreg_provider(&devp->vf_provider);
    return;
ordinary:
    vdin_nac_provider_unreg(devp, &devp->vf_provider);
}

""" + anchor)
driver = once(driver, "			vdin_nac_provider_unreg(devp, &devp->vf_provider);",
              "			vdin_arc_stop_normal_provider(devp);")
video.write_text(source)
vdin.write_text(driver)

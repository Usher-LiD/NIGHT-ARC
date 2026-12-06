/* Copy one valid header block of the frozen, unprotected chart slot
 * currently being read by VD1. Pixel decoding uses that very AFBCD. */
static int nac_frozen_show(struct seq_file *seq, void *unused)
{
	struct vdin_dev_s *d = vdin_get_dev(0);
	struct vf_entry *entry;
	struct vframe_s *vf;
	unsigned long head;
	unsigned int i;
	int ret = -EAGAIN;
	void *block;
	u8 bytes[16];

	if (!capable(CAP_SYS_ADMIN) || !d)
		return -EACCES;
	mutex_lock(&d->fe_lock);
	if (!(d->flags & VDIN_FLAG_DEC_STARTED) || !d->vfp || !d->afbce_info ||
	    !(d->vfp->pool_flag & VDIN_VF_POOL_FREEZE) || !d->afbce_mode ||
	    d->prop.hdcp_sts || d->mem_protected || d->secure_en ||
	    d->prop.color_format != TVIN_YUV444 ||
	    d->format_convert != VDIN_FORMAT_CONVERT_YUV_YUV444 ||
	    d->prop.fps != 24 || d->canvas_h != 2160 ||
	    !(R_VCBUS(0x4840) & BIT(8)) || d->afbce_info->frame_head_size < sizeof(bytes))
		goto out;
	for (i = 0; i < d->vfp->size && i < ARRAY_SIZE(d->afbce_info->fm_head_paddr); ++i) {
		entry = vf_get_master(d->vfp, i);
		if (!entry || !(entry->flag & VF_FLAG_FREEZED_FRAME))
			continue;
		vf = &entry->vf;
		head = d->afbce_info->fm_head_paddr[i];
		if (!head || vf->index != i || vf->compHeadAddr != head ||
		    vf->width != 3840 || vf->height != 2160 ||
		    vf->source_type != VFRAME_SOURCE_TYPE_HDMI ||
		    !(vf->type & VIDTYPE_COMPRESS) || vf->mem_sec ||
		    (vf->flag & VFRAME_FLAG_VIDEO_SECURE) ||
		    (R_VCBUS(0x4846) != head && R_VCBUS(0x4846) != (head >> 4)))
			continue;
		block = vdin_vmap(head, sizeof(bytes));
		if (!block)
			break;
		vdin_dma_flush(d, block, sizeof(bytes), DMA_FROM_DEVICE);
		memcpy(bytes, block, sizeof(bytes));
		vdin_unmap_phyaddr(block);
		if (READ_ONCE(d->prop.hdcp_sts) || READ_ONCE(d->mem_protected) ||
		    READ_ONCE(d->secure_en) || !(READ_ONCE(entry->flag) & VF_FLAG_FREEZED_FRAME) ||
		    (R_VCBUS(0x4846) != head && R_VCBUS(0x4846) != (head >> 4)))
			break;
		seq_printf(seq, "slot=%u head=%lx decoder=%x format=%x bitdepth=%x block=%*phN\n",
			   i, head, R_VCBUS(0x4846), R_VCBUS(0x41ad), vf->bitdepth,
			   (int)sizeof(bytes), bytes);
		ret = 0;
		break;
	}
out:
	mutex_unlock(&d->fe_lock);
	return ret;
}
DEFINE_SHOW_ATTRIBUTE(nac_frozen);

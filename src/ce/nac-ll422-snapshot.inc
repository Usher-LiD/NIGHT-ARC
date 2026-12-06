/* Test-only debugfs read of fixed chart rows from one published HDMI frame. */
#define NAC_CHART_STRIDE 11520
#define NAC_CHART_ROWS 16
struct nac_chart_snapshot {
	__le32 header[8];
	u8 rows[NAC_CHART_ROWS][NAC_CHART_STRIDE];
};

static bool nac_chart_protected(struct vdin_dev_s *d)
{
	return READ_ONCE(d->mem_protected) || READ_ONCE(d->secure_en) ||
		READ_ONCE(d->prop.hdcp_sts);
}

static int nac_chart_open(struct inode *inode, struct file *file)
{
	struct vdin_dev_s *d = vdin_get_dev(0);
	struct nac_chart_snapshot *snap;
	struct vf_entry *entry;
	struct vframe_s *vf;
	unsigned long base;
	unsigned int i;
	int ret = -EAGAIN;

	if (!capable(CAP_SYS_ADMIN) || !d)
		return -EACCES;
	snap = kvzalloc(sizeof(*snap), GFP_KERNEL);
	if (!snap)
		return -ENOMEM;
	mutex_lock(&d->fe_lock);
	if (!(d->flags & VDIN_FLAG_DEC_STARTED) || !d->vfp ||
	    (d->vfp->pool_flag & VDIN_VF_POOL_FREEZE) ||
	    !d->dv.dv_flag || !d->dv.low_latency ||
	    d->prop.color_format != TVIN_YUV422 ||
	    d->format_convert != VDIN_FORMAT_CONVERT_YUV_YUV444 ||
	    d->canvas_active_w != NAC_CHART_STRIDE || d->canvas_w != NAC_CHART_STRIDE ||
	    d->canvas_h != 2160 || d->vf_mem_size < NAC_CHART_STRIDE * 2160)
		goto unlock;
	if (nac_chart_protected(d)) {
		ret = -EACCES;
		goto unlock;
	}
	entry = receiver_vf_get(d->vfp);
	if (!entry)
		goto unlock;
	vf = &entry->vf;
	if (vf->mem_sec || (vf->flag & VFRAME_FLAG_VIDEO_SECURE)) {
		ret = -EACCES;
		goto put;
	}
	if (entry->status != VF_STATUS_RM || (vf->type & VIDTYPE_COMPRESS) ||
	    vf->source_type != VFRAME_SOURCE_TYPE_HDMI || vf->width != 3840 ||
	    vf->height != 2160 || vf->index >= d->canvas_max_num ||
	    vf->index >= ARRAY_SIZE(d->vf_mem_start) ||
	    entry == READ_ONCE(d->curr_wr_vfe) || entry == READ_ONCE(d->last_wr_vfe))
		goto put;
	base = d->vf_mem_start[vf->index];
	if (!base || vf->canvas0_config[0].phy_addr != base ||
	    vf->canvas0_config[0].width != NAC_CHART_STRIDE ||
	    vf->canvas0_config[0].height != 2160 || vf->canvas0_config[0].block_mode)
		goto put;
	snap->header[0] = cpu_to_le32(0x3143414e); /* NAC1 */
	snap->header[1] = cpu_to_le32(vf->index);
	snap->header[2] = cpu_to_le32(vf->type);
	snap->header[3] = cpu_to_le32(vf->bitdepth);
	snap->header[4] = cpu_to_le32(NAC_CHART_STRIDE);
	snap->header[5] = cpu_to_le32(NAC_CHART_ROWS);
	snap->header[6] = cpu_to_le32(360); /* chart row 0 centre */
	snap->header[7] = cpu_to_le32(96);
	for (i = 0; i < NAC_CHART_ROWS; i++) {
		u8 *row = vdin_vmap(base + (360 + 96*i) * NAC_CHART_STRIDE,
				    NAC_CHART_STRIDE);
		if (!row) {
			ret = -ENOMEM;
			goto put;
		}
		vdin_dma_flush(d, row, NAC_CHART_STRIDE, DMA_FROM_DEVICE);
		memcpy(snap->rows[i], row, NAC_CHART_STRIDE);
		vdin_unmap_phyaddr(row);
	}
	ret = nac_chart_protected(d) ? -EACCES : 0;
put:
	receiver_vf_put(vf, d->vfp);
unlock:
	mutex_unlock(&d->fe_lock);
	if (ret)
		kvfree(snap);
	else
		file->private_data = snap;
	return ret;
}

static ssize_t nac_chart_read(struct file *file, char __user *buf, size_t size,
			     loff_t *offset)
{
	return simple_read_from_buffer(buf, size, offset, file->private_data,
				       sizeof(struct nac_chart_snapshot));
}

static int nac_chart_close(struct inode *inode, struct file *file)
{
	kvfree(file->private_data);
	return 0;
}

static const struct file_operations nac_chart_fops = {
	.owner = THIS_MODULE,
	.open = nac_chart_open,
	.read = nac_chart_read,
	.release = nac_chart_close,
	.llseek = no_llseek,
};

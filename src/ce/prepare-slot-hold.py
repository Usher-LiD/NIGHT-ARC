"""Apply the single-slot diagnostic to a private copy of the pinned CE tree."""
from pathlib import Path
import sys

base = Path("common_drivers/drivers/media/vin/tvin/vdin")
driver = base / "vdin_drv.c"
frames = base / "vdin_vf.c"
header = base / "vdin_vf.h"


def replace(path, old, new):
    src = path.read_text()
    if src.count(old) != 1:
        raise ValueError(f"Unexpected source context in {path}: {old}")
    path.write_text(src.replace(old, new))


replace(header, "void *priv;\n};\n\nextern unsigned int dolby_size_byte;",
"""void *priv;
	/* All one-shot diagnostic state is protected by wr_lock. */
	struct {
		u64 epoch, address;
		unsigned int selections;
		struct vf_entry *entry;
	} nac_hold;
};

void vdin_slot_hold_arm(struct vf_pool *p, u64 epoch, u64 address);
void vdin_slot_hold_close(struct vf_pool *p);

extern unsigned int dolby_size_byte;""")
replace(frames, "p->max_size = size;", "memset(&p->nac_hold, 0, sizeof(p->nac_hold));\n\tp->max_size = size;")
replace(frames, "/* size: valid canvas quantity*/", """/* Only a returned normal frame can be detached. Its WL status rejects a
 * duplicate normal PUT while its list node is outside the writable list.
 */
static void release_slot_locked(struct vf_pool *p, const char *reason)
{
	struct vf_entry *entry = p->nac_hold.entry;

	if (entry) {
		list_add(&entry->list, &p->wr_list);
		p->wr_list_size++;
		pr_info("nac_slot_release epoch=%llu slot=%u selections=%u reason=%s\\n",
			p->nac_hold.epoch, entry->vf.index,
			p->nac_hold.selections, reason);
	}
	memset(&p->nac_hold, 0, sizeof(p->nac_hold));
}

void vdin_slot_hold_close(struct vf_pool *p)
{
	unsigned long flags;

	if (!p)
		return;
	spin_lock_irqsave(&p->wr_lock, flags);
	release_slot_locked(p, "close");
	spin_unlock_irqrestore(&p->wr_lock, flags);
}

void vdin_slot_hold_arm(struct vf_pool *p, u64 epoch, u64 address)
{
	unsigned long flags;

	spin_lock_irqsave(&p->wr_lock, flags);
	if (epoch && address && !p->nac_hold.epoch && p->size == 10) {
		p->nac_hold.epoch = epoch;
		p->nac_hold.address = address;
	}
	spin_unlock_irqrestore(&p->wr_lock, flags);
}

/* size: valid canvas quantity*/""")
replace(frames, "p->size = size;\n\n\t/*clear pool flag*/",
        "vdin_slot_hold_close(p);\n\tp->size = size;\n\n\t/*clear pool flag*/")
replace(frames, "/* if (p->master) */", "vdin_slot_hold_close(p);\n\t\t/* if (p->master) */")
replace(frames, "vfe->status = VF_STATUS_WM;\n\t\tp->wr_mode_size++;",
"""vfe->status = VF_STATUS_WM;
		p->wr_mode_size++;
		if (p->nac_hold.epoch) {
			if (p->nac_hold.selections < 45)
				p->nac_hold.selections++;
			else if (p->nac_hold.entry && ++p->nac_hold.selections == 63)
				release_slot_locked(p, "rotation");
		}""")
replace(frames, "if (master->status == VF_STATUS_RM)\n\t\t\tp->rd_mode_size--;\n\t\tmaster->status = VF_STATUS_WL;",
"""if (master->status == VF_STATUS_RM) {
			p->rd_mode_size--;
			if (p->nac_hold.epoch && p->nac_hold.selections == 45 &&
			    !p->nac_hold.entry && vf->index == 3 &&
			    vf->canvas0_config[0].phy_addr == p->nac_hold.address &&
			    vf->width == 3840 && vf->height == 2160 &&
			    (vf->type & VIDTYPE_VIU_422) && !(vf->type & VIDTYPE_COMPRESS) &&
			    !(p->pool_flag & VDIN_VF_POOL_FREEZE)) {
				master->status = VF_STATUS_WL;
				p->nac_hold.entry = master;
				pr_info("nac_slot_hold epoch=%llu slot=%u address=%#llx\\n",
					p->nac_hold.epoch, vf->index, p->nac_hold.address);
				spin_unlock_irqrestore(&p->wr_lock, flags);
				return;
			}
		}
		master->status = VF_STATUS_WL;""")
replace(driver, "vdin_vf_init(devp);\n\t/* config dolby mem base */",
"""vdin_vf_init(devp);
	if (nac_e4l_start && devp->nac_ext_pool->num_slots == 10 &&
	    devp->work_mode == VDIN_WORK_MD_NORMAL && !devp->game_mode &&
	    !(devp->flags & VDIN_FLAG_FORCE_RECYCLE) &&
	    !devp->double_wr && !devp->afbce_mode)
		vdin_slot_hold_arm(devp->vfp, devp->nac_ext_pool->epoch,
				   devp->nac_ext_pool->slots[3].mif_paddr);
	/* config dolby mem base */""")
replace(driver, "/* Close admission before any early stop return.",
        "vdin_slot_hold_close(devp->vfp);\n\n\t/* Close admission before any early stop return.")
replace(driver, "        vf_light_unreg_provider(provider);",
"""    {
        vdin_slot_hold_close(devp->vfp);
        vf_light_unreg_provider(provider);
    }""")
replace(driver, "devp->frame_cnt < 70", "devp->frame_cnt < 130")

if sys.argv[1:] == ["--through-stop"]:
    # IRQs are disabled synchronously on stop before the binding is removed.
    # Read the base on both sides of the stock acknowledgement. Emit only
    # observations that touch the target, including unstable transitions.
    replace(driver, "/*need clear write done flag*/\n\tsts = vdin_write_done_check(devp->addr_offset, devp);",
            """const struct vdin_nac_ext_pool *pool = devp->nac_ext_pool;
	bool sample = devp->index == 0 && pool && pool->num_slots == 10 &&
		      devp->frame_cnt >= 6 && devp->frame_cnt < 130 &&
		      !devp->double_wr && !devp->afbce_mode;
	u32 base = sample ? rd(devp->addr_offset, VDIN_WR_BADDR_LUMA) : 0;

	/*need clear write done flag*/
	sts = vdin_write_done_check(devp->addr_offset, devp);
	if (sample) {
		u32 after = rd(devp->addr_offset, VDIN_WR_BADDR_LUMA);
		u64 target = pool->slots[3].mif_paddr;

		if (((u64)base << 4) == target || ((u64)after << 4) == target)
			pr_info_ratelimited("nac_slot_irq epoch=%llu alloc=%llu gen=%llu irq=%d seq=%u base16=%#x after16=%#x check=%u\\n",
				(unsigned long long)pool->epoch,
				(unsigned long long)pool->slots[3].allocation_id,
				(unsigned long long)pool->slots[3].generation, irq,
				devp->stats.wr_done_irq_cnt, base, after, sts);
	}""")
    # Keep the previous rotation trial reproducible. In this diagnostic the
    # entry remains outside wr_list until the hardware-close call returns.
    replace(frames, '''else if (p->nac_hold.entry && ++p->nac_hold.selections == 63)
				release_slot_locked(p, "rotation");''',
            '''else if (p->nac_hold.entry && p->nac_hold.selections < 63)
				p->nac_hold.selections++;''')
    replace(header, "void vdin_slot_hold_close(struct vf_pool *p);",
            "void vdin_slot_hold_close(struct vf_pool *p);\n"
            "void vdin_slot_hold_begin_stop(struct vf_pool *p);\n"
            "bool vdin_slot_hold_after_hw_close(struct vf_pool *p, u64 epoch, u64 address);")
    replace(frames, "void vdin_slot_hold_arm(struct vf_pool *p,",
            '''void vdin_slot_hold_begin_stop(struct vf_pool *p)
{
	unsigned long flags;

	if (!p)
		return;
	spin_lock_irqsave(&p->wr_lock, flags);
	if (!p->nac_hold.entry)
		release_slot_locked(p, "stop_before_hold");
	spin_unlock_irqrestore(&p->wr_lock, flags);
}

bool vdin_slot_hold_after_hw_close(struct vf_pool *p, u64 epoch, u64 address)
{
	unsigned long flags;
	bool matched;

	if (!p)
		return false;
	spin_lock_irqsave(&p->wr_lock, flags);
	matched = p->nac_hold.entry && p->nac_hold.epoch == epoch &&
		  p->nac_hold.address == address && p->nac_hold.entry->vf.index == 3 &&
		  p->nac_hold.selections == 63;
	release_slot_locked(p, "after_hw_close");
	spin_unlock_irqrestore(&p->wr_lock, flags);
	return matched;
}

void vdin_slot_hold_arm(struct vf_pool *p,''')
    replace(driver, "vdin_slot_hold_close(devp->vfp);\n\n\t/* Close admission",
            "vdin_slot_hold_begin_stop(devp->vfp);\n\n\t/* Close admission")
    replace(driver, 'vdin_nac_sample_stop(devp, "before_hw_close");\n\tvdin_hw_close(devp);',
            'vdin_nac_sample_stop(devp, "before_hw_close");\n\tvdin_hw_close(devp);\n'
            '''	if (devp->nac_ext_pool && devp->nac_ext_pool->num_slots == 10) {
		const struct vdin_nac_ext_pool *pool = devp->nac_ext_pool;

		if (vdin_slot_hold_after_hw_close(devp->vfp, pool->epoch,
						  pool->slots[3].mif_paddr))
			pr_info("nac_stopped_slot epoch=%llu slot=3 alloc=%llu gen=%llu address=%#llx\\n",
				(unsigned long long)pool->epoch,
				(unsigned long long)pool->slots[3].allocation_id,
				(unsigned long long)pool->slots[3].generation,
				(unsigned long long)pool->slots[3].mif_paddr);
	} else {
		vdin_slot_hold_close(devp->vfp);
	}''')

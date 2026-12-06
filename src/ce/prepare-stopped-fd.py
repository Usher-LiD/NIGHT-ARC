"""Add the single-start, post-close slot-3 diagnostic to the private CE tree."""
from pathlib import Path
import sys

media = Path("common_drivers/drivers/media")
vdin = media / "vin/tvin/vdin"
core = media / "nac_core"


def change(path, before, after):
    source = path.read_text()
    if source.count(before) != 1:
        raise ValueError(f"Unexpected context in {path}: {before}")
    path.write_text(source.replace(before, after))


change(vdin / "vdin_vf.h", "unsigned int selections;",
       "unsigned int selections, target_turn, irq_matches, irq_seq;")
change(vdin / "vdin_vf.c", "if (p->nac_hold.epoch) {",
       """if (p->nac_hold.epoch) {
			if (vfe->vf.index == 3) {
				p->nac_hold.target_turn++;
				p->nac_hold.irq_matches = 0;
				p->nac_hold.irq_seq = 0;
			}""")
drv = vdin / "vdin_drv.c"
change(drv, "bool ever_start_attempted;", "unsigned int stopped_irq;\n    bool ever_start_attempted;")
change(drv, "u32 base = sample ?", """unsigned int turn = 0;
	unsigned long irqflags;
	struct vf_pool *fp = devp->vfp;
	u32 base;

	if (sample && fp) {
		spin_lock_irqsave(&fp->wr_lock, irqflags);
		turn = fp->nac_hold.target_turn;
		spin_unlock_irqrestore(&fp->wr_lock, irqflags);
	}
	base = sample ?""")
change(drv, "if (((u64)base << 4) == target || ((u64)after << 4) == target)\n",
       """if (fp && (((u64)base << 4) == target || ((u64)after << 4) == target)) {
			spin_lock_irqsave(&fp->wr_lock, irqflags);
			if (fp->nac_hold.epoch == pool->epoch) {
				if (fp->nac_hold.irq_matches < 2)
					fp->nac_hold.irq_matches++;
				fp->nac_hold.irq_seq = turn && turn == fp->nac_hold.target_turn &&
					!fp->nac_hold.entry && base == after && sts ?
					devp->stats.wr_done_irq_cnt : 0;
			}
			spin_unlock_irqrestore(&fp->wr_lock, irqflags);
		}
		if (((u64)base << 4) == target || ((u64)after << 4) == target)
""")
change(drv, "if (vdin_slot_hold_after_hw_close(devp->vfp, pool->epoch,",
       """unsigned int seq;
		unsigned long flags;
		struct vf_pool *fp = devp->vfp;

		spin_lock_irqsave(&fp->wr_lock, flags);
		seq = fp->nac_hold.irq_matches == 1 ? fp->nac_hold.irq_seq : 0;
		spin_unlock_irqrestore(&fp->wr_lock, flags);
		if (vdin_slot_hold_after_hw_close(devp->vfp, pool->epoch,""")
change(drv, "pool->slots[3].mif_paddr))\n\t\t\tpr_info", """pool->slots[3].mif_paddr)) {
			devp->nac_binding->stopped_irq = seq;
			pr_info""")
change(drv, "(unsigned long long)pool->slots[3].mif_paddr);\n\t} else",
       "(unsigned long long)pool->slots[3].mif_paddr);\n\t\t}\n\t} else")
signature = "bool vdin_nac_stopped_slot(u64 epoch, u64 allocation, u64 generation, u64 seq)"
change(vdin / "vdin_drv.h", "struct device *vdin_nac_capture_target(", signature + ";\nstruct device *vdin_nac_capture_target(")
change(drv, "struct device *vdin_nac_capture_target(", signature + """
{
	struct vdin_dev_s *d;
	bool ok = false;

	mutex_lock(&vdin_nac_api_lock);
	d = vdin_nac_ready_devp;
	if (d) {
		const struct vdin_nac_binding *b;

		mutex_lock(&d->fe_lock);
		b = d->nac_binding;
		ok = b && !d->nac_removing && !d->nac_session_file &&
		     !(d->flags & VDIN_FLAG_DEC_STARTED) && b->ever_start_attempted &&
		     b->stop_entered && seq && b->stopped_irq == seq &&
		     b->view.num_slots == 10 && b->view.epoch == epoch &&
		     b->view.slots[3].allocation_id == allocation &&
		     b->view.slots[3].generation == generation;
		mutex_unlock(&d->fe_lock);
	}
	mutex_unlock(&vdin_nac_api_lock);
	return ok;
}

struct device *vdin_nac_capture_target(""")
signature = "int nac_core_stopped_fd(const u64 id[4])"
change(core / "nac_core_owner.h", "struct file;", "struct file;\n" + signature + ";")
change(core / "nac_core_owner.c", "int nac_core_owner_bind_file(", signature + """
{
	struct nac_core_owner_pool *owner;
	struct dma_buf *buf = NULL;
	int fd;

	if (!vdin_nac_stopped_slot(id[0], id[1], id[2], id[3]))
		return -ESTALE;
	mutex_lock(&nac_core_owner_lock);
	owner = nac_core_owner_active;
	if (owner && owner->file_managed && !owner->bound &&
	    owner->epoch == id[0] && owner->allocation_ids[3] == id[1] &&
	    owner->generations[3] == id[2] && owner->uvm_dmabufs[3] &&
	    dmabuf_is_uvm(owner->uvm_dmabufs[3])) {
		buf = owner->uvm_dmabufs[3];
		get_dma_buf(buf);
	}
	mutex_unlock(&nac_core_owner_lock);
	if (!buf)
		return -ESTALE;
	fd = dma_buf_fd(buf, O_CLOEXEC);
	if (fd < 0)
		dma_buf_put(buf);
	return fd;
}

int nac_core_owner_bind_file(""")
change(core / "nac_core_receiver.c", "static const struct file_operations capture_bind_fops",
       """static long stopped_fd_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
	u64 id[4];

	if (cmd != _IOW('L', 0x73, u64[4]))
		return -ENOTTY;
	if (!capable(CAP_SYS_ADMIN))
		return -EPERM;
	if (copy_from_user(id, (void __user *)arg, sizeof(id)))
		return -EFAULT;
	return nac_core_stopped_fd(id);
}

static const struct file_operations capture_bind_fops""")
change(core / "nac_core_receiver.c", ".write = capture_bind_write,",
       ".write = capture_bind_write,\n    .unlocked_ioctl = stopped_fd_ioctl,")

if "--live" in sys.argv[1:]:
    change(vdin / "vdin_vf.h", "unsigned int selections, target_turn",
           "bool live_claimed;\n		unsigned int selections, target_turn")
    change(vdin / "vdin_vf.c", 'release_slot_locked(p, "close");',
           'if (!p->nac_hold.live_claimed)\n		release_slot_locked(p, "close");')
    live = "bool vdin_nac_claim_live(u64 epoch, u64 allocation, u64 gen, u64 seq)"
    change(vdin / "vdin_drv.h", "bool vdin_nac_stopped_slot(",
           live + ";\nbool vdin_nac_stopped_slot(")
    change(drv, "bool vdin_nac_stopped_slot(", live + """
{
	struct vdin_dev_s *d;
	bool ok = false;

	mutex_lock(&vdin_nac_api_lock);
	d = vdin_nac_ready_devp;
	if (d) {
		struct vdin_nac_binding *b;
		struct vf_pool *p;
		unsigned long flags;

		mutex_lock(&d->fe_lock);
		b = d->nac_binding;
		p = d->vfp;
		if (b && p && !d->nac_removing && d->nac_session_file &&
		    (d->flags & VDIN_FLAG_DEC_STARTED) && !b->stop_entered &&
		    b->ever_start_attempted && b->view.num_slots == 10 &&
		    b->view.epoch == epoch && b->view.slots[3].allocation_id == allocation &&
		    b->view.slots[3].generation == gen && seq) {
			spin_lock_irqsave(&p->wr_lock, flags);
			ok = p->nac_hold.entry && p->nac_hold.entry->vf.index == 3 &&
			     p->nac_hold.epoch == epoch && !p->nac_hold.live_claimed &&
			     p->nac_hold.address == b->view.slots[3].mif_paddr &&
			     p->nac_hold.irq_matches == 1 && p->nac_hold.irq_seq == seq &&
			     p->nac_hold.selections >= 48;
			if (ok)
				p->nac_hold.live_claimed = true;
			spin_unlock_irqrestore(&p->wr_lock, flags);
		}
		mutex_unlock(&d->fe_lock);
	}
	mutex_unlock(&vdin_nac_api_lock);
	return ok;
}

bool vdin_nac_stopped_slot(""")
    for path in (core / "nac_core_owner.c", core / "nac_core_owner.h"):
        change(path, "int nac_core_stopped_fd(const u64 id[4])",
               "int nac_core_stopped_fd(const u64 id[4], bool live)")
    change(core / "nac_core_owner.c", "if (!vdin_nac_stopped_slot(id[0], id[1], id[2], id[3]))",
           """if (live ? !vdin_nac_claim_live(id[0], id[1], id[2], id[3]) :
		   !vdin_nac_stopped_slot(id[0], id[1], id[2], id[3]))""")
    change(core / "nac_core_owner.c", "owner->file_managed && !owner->bound &&",
           "owner->file_managed && owner->bound == live &&")
    change(core / "nac_core_receiver.c", "if (cmd != _IOW('L', 0x73, u64[4]))",
           "bool live = cmd == _IOW('L', 0x74, u64[4]);\n\n	if (!live && cmd != _IOW('L', 0x73, u64[4]))")
    change(core / "nac_core_receiver.c", "return nac_core_stopped_fd(id);",
           "return nac_core_stopped_fd(id, live);")

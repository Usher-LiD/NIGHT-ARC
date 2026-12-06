"""Extend the private live-FD diagnostic with a bounded three-frame trial."""
from pathlib import Path

media = Path("common_drivers/drivers/media")
vdin = media / "vin/tvin/vdin"
vf, hdr, drv = (vdin / n for n in ("vdin_vf.c", "vdin_vf.h", "vdin_drv.c"))
core = media / "nac_core"
owner, receiver = (core / n for n in ("nac_core_owner.c", "nac_core_receiver.c"))

def edit(path, before, after):
    s = path.read_text()
    if s.count(before) != 1:
        raise ValueError((path, before))
    path.write_text(s.replace(before, after))

edit(hdr, "bool live_claimed;", """bool live_claimed;
        unsigned int retained;
        struct {
            u64 address;
            unsigned int turn, matches, seq;
            struct vf_entry *entry;
            bool claimed, returned;
        } burst[10];""")
edit(vf, "if (vfe->vf.index == 3) {", """if (vfe->vf.index < 10) {
                typeof(p->nac_hold.burst[0]) *s = &p->nac_hold.burst[vfe->vf.index];
                if (s->returned) {
                    pr_info("nac_burst_reuse epoch=%llu slot=%u seq=%u\\n",
                            p->nac_hold.epoch, vfe->vf.index, s->seq);
                    s->returned = false;
                }
                s->turn++;
                s->seq = s->matches = 0;
            }
            if (vfe->vf.index == 3) {""")
start = vf.read_text().index("if (p->nac_hold.epoch && p->nac_hold.selections == 45")
end = vf.read_text().index("spin_unlock_irqrestore", start)
edit(vf, vf.read_text()[start:end], """if (p->nac_hold.epoch && p->nac_hold.selections >= 45 &&
                p->nac_hold.retained < 3 && vf->index < 10 &&
                vf->canvas0_config[0].phy_addr == p->nac_hold.burst[vf->index].address &&
                vf->width == 3840 && vf->height == 2160 &&
                (vf->type & VIDTYPE_VIU_422) && !(vf->type & VIDTYPE_COMPRESS) &&
                !(p->pool_flag & VDIN_VF_POOL_FREEZE)) {
                typeof(p->nac_hold.burst[0]) *s = &p->nac_hold.burst[vf->index];

                    master->status = VF_STATUS_WL;
                    s->entry = master;
                    p->nac_hold.retained++;
                    pr_info("nac_burst_hold epoch=%llu slot=%u seq=%u\\n",
                            p->nac_hold.epoch, vf->index, s->seq);
                """)
edit(vf, "p->nac_hold.retained < 3 && vf->index < 10 &&", "p->nac_hold.retained < 3 && vf->index < 10 && p->nac_hold.burst[vf->index].matches == 1 && p->nac_hold.burst[vf->index].seq && !p->nac_hold.burst[vf->index].entry &&")
edit(drv, "vdin_slot_hold_arm(devp->vfp, devp->nac_ext_pool->epoch,", """{
        unsigned long flags;
        unsigned int i;
        vdin_slot_hold_arm(devp->vfp, devp->nac_ext_pool->epoch,""")
edit(drv, "devp->nac_ext_pool->slots[3].mif_paddr);\n", """devp->nac_ext_pool->slots[3].mif_paddr);
        spin_lock_irqsave(&devp->vfp->wr_lock, flags);
        for (i = 0; i < 10; i++)
            devp->vfp->nac_hold.burst[i].address = devp->nac_ext_pool->slots[i].mif_paddr;
        spin_unlock_irqrestore(&devp->vfp->wr_lock, flags);
    }
""")
# Serialize both register observations, acknowledgement and per-turn accounting
# with writer selection. Ambiguous samples invalidate both candidate slots.
a = drv.read_text().index("if (sample && fp) {")
b = drv.read_text().index("if (fp &&", a)
edit(drv, drv.read_text()[a:b], """if (sample && fp)
        spin_lock_irqsave(&fp->wr_lock, irqflags);
    base = sample ? rd(devp->addr_offset, VDIN_WR_BADDR_LUMA) : 0;
    sts = vdin_write_done_check(devp->addr_offset, devp);
    if (sample) {
        u32 after = rd(devp->addr_offset, VDIN_WR_BADDR_LUMA);
        u64 target = pool->slots[3].mif_paddr;
        if (fp) {
            unsigned int i;
            turn = fp->nac_hold.target_turn;
            for (i = 0; fp->nac_hold.epoch == pool->epoch && i < 10; i++) {
                typeof(fp->nac_hold.burst[0]) *s = &fp->nac_hold.burst[i];
                if (s->address != ((u64)base << 4) && s->address != ((u64)after << 4))
                    continue;
                if (s->matches < 2)
                    s->matches++;
                if (s->entry)
                    pr_err("nac_burst_write_while_held epoch=%llu slot=%u\\n", pool->epoch, i);
                s->seq = !s->entry && s->turn && sts && base == after ?
                         devp->stats.wr_done_irq_cnt : 0;
            }
            spin_unlock_irqrestore(&fp->wr_lock, irqflags);
        }
        """)
sig = "int vdin_nac_burst_op(const u64 id[4], bool release)"
edit(vdin/"vdin_drv.h","bool vdin_nac_claim_live(", sig+";\nbool vdin_nac_claim_live(")
edit(drv,"bool vdin_nac_claim_live(",sig+"""
{
    struct vdin_dev_s *d;
    int ret = -ESTALE;
    mutex_lock(&vdin_nac_api_lock);
    d = vdin_nac_ready_devp;
    if (d && id[1] < 10) {
        struct vdin_nac_binding *b;
        struct vf_pool *p;
        unsigned long flags;
        mutex_lock(&d->fe_lock);
        b = d->nac_binding;
        p = d->vfp;
        if (b && p && !d->nac_removing && d->nac_session_file &&
            (d->flags & VDIN_FLAG_DEC_STARTED) && !b->stop_entered &&
            b->view.num_slots == 10 && b->view.epoch == id[0]) {
            typeof(p->nac_hold.burst[0]) *s = &p->nac_hold.burst[id[1]];
            spin_lock_irqsave(&p->wr_lock, flags);
            if (p->nac_hold.epoch == id[0] && s->entry &&
                s->address == b->view.slots[id[1]].mif_paddr &&
                s->entry->vf.index == id[1] && s->matches == 1 &&
                s->seq && s->seq == id[2] && s->claimed == release) {
                ret = 0;
                if (release) {
                    list_add_tail(&s->entry->list, &p->wr_list);
                    p->wr_list_size++;
                    s->entry = NULL;
                    s->returned = true;
                    pr_info("nac_burst_return epoch=%llu slot=%llu seq=%llu\\n",
                            id[0], id[1], id[2]);
                }
                s->claimed = !release;
            }
            spin_unlock_irqrestore(&p->wr_lock, flags);
        }
        mutex_unlock(&d->fe_lock);
    }
    mutex_unlock(&vdin_nac_api_lock);
    return ret;
}

bool vdin_nac_claim_live(""")
sig = "int nac_core_burst_fd(const u64 id[4])"
edit(core/"nac_core_owner.h","int nac_core_stopped_fd(",sig+";\nint nac_core_stopped_fd(")
edit(owner,"int nac_core_stopped_fd(",sig+"""
{
    struct nac_core_owner_pool *owner;
    struct dma_buf *buf = NULL;
    int fd;
    if (id[1] >= 10)
        return -EINVAL;
    mutex_lock(&nac_core_owner_lock);
    owner = nac_core_owner_active;
    if (owner && owner->file_managed && owner->bound && owner->epoch == id[0])
        buf = owner->uvm_dmabufs[id[1]];
    if (buf)
        get_dma_buf(buf);
    mutex_unlock(&nac_core_owner_lock);
    if (!buf)
        return -ESTALE;
    fd = vdin_nac_burst_op(id, false);
    if (!fd)
        fd = dma_buf_fd(buf, O_CLOEXEC);
    if (fd < 0)
        dma_buf_put(buf);
    return fd;
}

int nac_core_stopped_fd(""")
edit(receiver,"static long stopped_fd_ioctl", "#include <linux/sync_file.h>\nextern "+sig.replace("nac_core_burst_fd(const u64 id[4])","vdin_nac_burst_op(const u64 id[4], bool release)")+";\nstatic long stopped_fd_ioctl")
edit(receiver,"if (!live && cmd !=", """if (cmd == _IOW('L', 0x75, u64[4]) || cmd == _IOW('L', 0x76, u64[4])) {
        struct dma_fence *f;
        int status;
        if (!capable(CAP_SYS_ADMIN))
            return -EPERM;
        if (copy_from_user(id, (void __user *)arg, sizeof(id)))
            return -EFAULT;
        if (cmd == _IOW('L', 0x75, u64[4]))
            return nac_core_burst_fd(id);
        if (id[3] > INT_MAX)
            return -EINVAL;
        f = sync_file_get_fence(id[3]);
        if (!f)
            return -EINVAL;
        status = dma_fence_get_status(f);
        dma_fence_put(f);
        return status == 1 ? vdin_nac_burst_op(id, true) :
               (status < 0 ? status : -EAGAIN);
    }
    if (!live && cmd !=""")

"""Add pre-start imports of the same UVM objects subsequently returned by CLAIM."""
from pathlib import Path

media = Path("common_drivers/drivers/media")
core = media / "nac_core"
vdin = media / "vin/tvin/vdin"


def before(path, marker, addition):
    source = path.read_text()
    if source.count(marker) != 1:
        raise ValueError((path, marker))
    path.write_text(source.replace(marker, addition + marker))


check = "bool vdin_nac_preimport_ok(struct file *file, const u64 id[4], u64 alloc, u64 gen)"
export = "int nac_ll422_preimport_fd(const u64 id[4], struct file *vdin)"
before(vdin / "vdin_drv.h", "int vdin_nac_burst_op(", check + ";\n")
before(vdin / "vdin_drv.c", "int vdin_nac_burst_op(", check + """
{
    struct vdin_dev_s *d;
    struct vdin_nac_binding *b;
    bool ok = false;

    mutex_lock(&vdin_nac_api_lock);
    d = vdin_nac_ready_devp;
    if (d && id[1] < 10) {
        mutex_lock(&d->fe_lock);
        b = d->nac_binding;
        if (b && d->nac_session_file == file && !d->nac_removing &&
            !b->stop_entered && !b->ever_start_attempted &&
            !(d->flags & VDIN_FLAG_DEC_STARTED) && !d->secure_en &&
            !d->mem_protected && !d->prop.hdcp_sts &&
            nac_pool_is_ll422(&b->view) &&
            b->view.num_slots == 10 && b->view.epoch == id[0] &&
            b->view.slots[id[1]].allocation_id == alloc &&
            b->view.slots[id[1]].generation == gen)
            ok = true;
        mutex_unlock(&d->fe_lock);
    }
    mutex_unlock(&vdin_nac_api_lock);
    return ok;
}

""")
owner = core / "nac_core_owner.c"
before(owner, "#include <linux/file.h>", "#include <linux/highmem.h>\n")
before(owner, '    exp_info.exp_name = "nac-vdin-frame";', """
    /* Pre-start imports precede the first VDIN write. Initialize all bytes
     * before any device attaches to this fresh non-protected CMA allocation. */
    if (bytes == NAC_FRAME_BYTES_FOR(NAC_LL422_STRIDE_FOR(3840U), 2160U) ||
        bytes == NAC_FRAME_BYTES_FOR(NAC_LL422_STRIDE_FOR(2560U), 1440U) ||
        bytes == NAC_FRAME_BYTES_FOR(NAC_LL422_STRIDE_FOR(1920U), 1080U)) {
        unsigned int p;
        for (p = 0; p < bytes >> PAGE_SHIFT; p++) {
            struct page *page = nth_page(slot->first_page, p);
            clear_highpage(page);
            flush_dcache_page(page);
        }
        cond_resched();
    }
""")
before(core / "nac_core_owner.h", "int nac_core_burst_fd(", export + ";\n")
before(owner, "int nac_core_burst_fd(", export + """
{
    struct nac_core_owner_pool *owner;
    struct dma_buf *buf = NULL;
    u64 alloc = 0, gen = 0;
    int fd;

    if (!id[0] || id[1] >= NAC_CORE_OWNER_SLOTS || id[3])
        return -EINVAL;
    mutex_lock(&nac_core_owner_lock);
    owner = nac_core_owner_active;
    if (owner && owner->file_managed && owner->bound && owner->epoch == id[0] &&
        owner->ll422 &&
        owner->frame_bytes == NAC_FRAME_BYTES_FOR(owner->stride_bytes, owner->height)) {
        buf = owner->uvm_dmabufs[id[1]];
        if (buf) {
            get_dma_buf(buf);
            alloc = owner->allocation_ids[id[1]];
            gen = owner->generations[id[1]];
        }
    }
    mutex_unlock(&nac_core_owner_lock);
    if (!buf)
        return -ESTALE;
    fd = vdin_nac_preimport_ok(vdin, id, alloc, gen) ?
        dma_buf_fd(buf, O_CLOEXEC) : -ESTALE;
    if (fd < 0)
        dma_buf_put(buf);
    return fd;
}

""")
before(core / "nac_core_receiver.c", "    if (cmd == _IOW('L', 0x75, u64[4]) ||", """
    if (cmd == _IOW('L', 0x78, u64[4])) {
        struct file *vdin;
        int fd;
        if (!file_inode(file)->i_private || !capable(CAP_SYS_ADMIN))
            return -EPERM;
        if (copy_from_user(id, (void __user *)arg, sizeof(id)))
            return -EFAULT;
        if (id[2] > INT_MAX)
            return -EINVAL;
        vdin = fget(id[2]);
        if (!vdin)
            return -EBADF;
        fd = nac_ll422_preimport_fd(id, vdin);
        fput(vdin);
        return fd;
    }
""")

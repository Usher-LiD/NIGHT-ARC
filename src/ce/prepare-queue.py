"""Expose qualified write completions through a bounded FIFO on capture_bind."""
from pathlib import Path
from runpy import run_path
ctx = run_path(str(Path(__file__).with_name("prepare-stream.py")))
edit, drv, vf, hdr = (ctx[k] for k in ("edit","drv","vf","hdr"))
receiver = ctx["base"]["receiver"]

edit(hdr, "bool claimed, returned;", "bool claimed, returned, leased, gpu_done;")
edit(hdr, "void vdin_slot_hold_close(", "void vdin_queue_recycle_locked(struct vf_pool *p, unsigned int i);\nvoid vdin_slot_hold_close(")
edit(vf, "void vdin_slot_hold_close(", """/* wr_lock serializes both release orders with writable-list selection. */
void vdin_queue_recycle_locked(struct vf_pool *p, unsigned int i)
{
    typeof(p->nac_hold.burst[0]) *s = &p->nac_hold.burst[i];

    if (!s->entry || !s->gpu_done)
        return;
    list_add(&s->entry->list, &p->wr_list);
    p->wr_list_size++;
    s->entry = NULL;
    s->leased = false;
    s->returned = true;
    s->returned_seq = s->seq;
    pr_info("nac_burst_return epoch=%llu slot=%u seq=%u\\n", p->nac_hold.epoch, i, s->seq);
}

void vdin_slot_hold_close(""")
a=vf.read_text().index("if (p->nac_hold.epoch && p->nac_hold.selections >= 45")
b=vf.read_text().index("master->status = VF_STATUS_WL;\n\t\tvf_pool_put",a)
edit(vf, vf.read_text()[a:b], "}\n\t\t")
edit(vf, "master->status = VF_STATUS_WL;\n\t\tvf_pool_put", """master->status = VF_STATUS_WL;
        if (vf->index < 10 && p->nac_hold.burst[vf->index].leased) {
            typeof(p->nac_hold.burst[0]) *s = &p->nac_hold.burst[vf->index];
            s->entry = master;
            pr_info("nac_queue_display epoch=%llu slot=%u seq=%u\\n",
                    p->nac_hold.epoch, vf->index, s->seq);
            vdin_queue_recycle_locked(p, vf->index);
            spin_unlock_irqrestore(&p->wr_lock, flags);
            return;
        }
        vf_pool_put""")
# Preserve lease protection during an early stop until vdin_hw_close returns.
edit(vf, "if (!p->nac_hold.entry)\n", "if (!p->nac_hold.entry && !p->nac_hold.retained)\n")
edit(vf, "if (!p->nac_hold.live_claimed)", "if (!p->nac_hold.live_claimed && !p->nac_hold.retained)")

queue_code = """
#include <linux/poll.h>
#include <linux/kfifo.h>
struct nac_frame_notice { u64 epoch, slot, seq, irq_ns; };
/* VDIN0 has one diagnostic epoch per boot. Three pending GPU reads maximum. */
static DEFINE_KFIFO(nac_frame_fifo, struct nac_frame_notice, 16);
static DEFINE_SPINLOCK(nac_fifo_lock);
static DECLARE_WAIT_QUEUE_HEAD(nac_frame_wait);
static unsigned int nac_trial_frames = 360;
module_param(nac_trial_frames, uint, 0600);

__poll_t vdin_nac_queue_poll(struct file *file, poll_table *wait)
{
    poll_wait(file, &nac_frame_wait, wait);
    return !kfifo_is_empty(&nac_frame_fifo) ? EPOLLIN | EPOLLRDNORM : 0;
}

int vdin_nac_queue_pop(u64 id[4])
{
    struct nac_frame_notice item;
    if (!kfifo_out_spinlocked(&nac_frame_fifo, &item, 1, &nac_fifo_lock))
        return -EAGAIN;
    memcpy(id, &item, sizeof(item));
    return 0;
}

static bool vdin_nac_queue_push(u64 epoch, unsigned int slot, unsigned int seq, u64 ns)
{
    struct nac_frame_notice item = { epoch, slot, seq, ns };
    return kfifo_in_spinlocked(&nac_frame_fifo, &item, 1, &nac_fifo_lock) == 1;
}
"""
edit(drv, '#include "vdin_drv.h"', '#include "vdin_drv.h"\n'+queue_code)
edit(drv, "if (s->entry)\n                    pr_err", "if (s->leased) {\n                    pr_err")
edit(drv, "pool->epoch, i);\n                s->seq", "pool->epoch, i);\n                    continue;\n                }\n                s->seq")
edit(drv, """s->returned_seq = 0;
                    }""", """s->returned_seq = 0;
                    }
                    if (fp->nac_hold.selections >= 45 && s->matches == 1 &&
                        fp->nac_hold.retained < (READ_ONCE(nac_trial_frames) == 2160 ? 2160 : 360) &&
                        fp->nac_hold.outstanding < 3) {
                        struct vf_entry *v = &fp->master[i];
                        unsigned int state = READ_ONCE(v->status);
                        if (!(v->flag & VF_FLAG_NORMAL_FRAME) ||
                            (state != VF_STATUS_WM && state != VF_STATUS_RL && state != VF_STATUS_RM) ||
                            (fp->pool_flag & VDIN_VF_POOL_FREEZE) || v->vf.index != i ||
                            v->vf.canvas0_config[0].phy_addr != s->address ||
                            v->vf.width != 3840 || v->vf.height != 2160 ||
                            !(v->vf.type & VIDTYPE_VIU_422) || (v->vf.type & VIDTYPE_COMPRESS))
                            continue;
                        if (vdin_nac_queue_push(pool->epoch, i, s->seq, s->irq_ns)) {
                            s->leased = true;
                            s->gpu_done = false;
                            s->claimed = false;
                            fp->nac_hold.retained++;
                            fp->nac_hold.outstanding++;
                            pr_info("nac_burst_hold epoch=%llu slot=%u seq=%u irq_ns=%llu\\n",
                                    pool->epoch, i, s->seq, s->irq_ns);
                            wake_up_interruptible(&nac_frame_wait);
                        }
                    }""")
edit(drv, "p->nac_hold.epoch == id[0] && s->entry &&","p->nac_hold.epoch == id[0] && s->leased && !s->gpu_done &&")
edit(drv, "s->entry->vf.index == id[1] && s->matches == 1 &&","p->master[id[1]].vf.index == id[1] && s->matches == 1 &&")
a=drv.read_text().index('list_add_tail(&s->entry->list')
b=drv.read_text().index('                s->claimed = !release;',a)
edit(drv,drv.read_text()[a:b],'''s->gpu_done = true;
                    p->nac_hold.outstanding--;
                    pr_info("nac_queue_gpu epoch=%llu slot=%llu seq=%llu\\n", id[0], id[1], id[2]);
                    vdin_queue_recycle_locked(p, id[1]);
                }
''')
edit(receiver,"#include <linux/sync_file.h>", """#include <linux/sync_file.h>
#include <linux/poll.h>
extern __poll_t vdin_nac_queue_poll(struct file *, poll_table *);
extern int vdin_nac_queue_pop(u64 id[4]);""")
anchor="if (cmd == _IOW('L', 0x75, u64[4]) ||"
edit(receiver,anchor,"""if (cmd == _IOR('L', 0x77, u64[4])) {
        int rc;
        if (!capable(CAP_SYS_ADMIN))
            return -EPERM;
        rc = vdin_nac_queue_pop(id);
        if (rc)
            return rc;
        return copy_to_user((void __user *)arg, id, sizeof(id)) ? -EFAULT : 0;
    }
    """+anchor)
edit(receiver,".unlocked_ioctl = stopped_fd_ioctl,", ".unlocked_ioctl = stopped_fd_ioctl,\n    .poll = vdin_nac_queue_poll,")

# Corroborate the hardware address with the native provider's accepted descriptor.
# Both callbacks may arrive first. Never carry a timestamp across writer selection.
edit(hdr, 'unsigned int retained, outstanding;', '''unsigned int retained, outstanding, done_seq, delivered_seq;
        u64 done_ns;''')
edit(hdr, 'u64 irq_ns;', 'u64 irq_ns, published_ns, requested_ns;')
edit(hdr, 'void vdin_queue_recycle_locked(', 'void vdin_queue_pair_locked(struct vf_pool *fp, unsigned int i);\nvoid vdin_queue_recycle_locked(')
edit(vf, 's->turn++;', 's->turn++;\n                s->published_ns = s->requested_ns = 0;')
anchor = 'void provider_vf_put(struct vf_entry *vfe, struct vf_pool *p)\n{\n\tunsigned long flags;'
edit(vf, anchor, anchor + '''
    unsigned int turn = 0, i = vfe->vf.index;
    u64 published_ns = 0;
''')
anchor = 'vfe->status = VF_STATUS_RL;\n\tvf_pool_put(vfe, &p->rd_list);\n\tp->rd_list_size++;\n\tp->wr_mode_size--;\n\tspin_unlock_irqrestore(&p->rd_lock, flags);'
edit(vf, anchor, '''if (READ_ONCE(p->nac_hold.epoch) && i < 10 && vfe == &p->master[i]) {
        turn = READ_ONCE(p->nac_hold.burst[i].turn);
        published_ns = ktime_get_ns();
    }
    ''' + anchor + '''
    if (turn) {
        spin_lock_irqsave(&p->wr_lock, flags);
        if (turn == p->nac_hold.burst[i].turn) {
            p->nac_hold.burst[i].published_ns = published_ns;
            vdin_queue_pair_locked(p, i);
        }
        spin_unlock_irqrestore(&p->wr_lock, flags);
    }''')
start = drv.read_text().index('                    if (fp->nac_hold.selections >= 45')
end = drv.read_text().index('\n                    }', start) + len('\n                    }')
lease = drv.read_text()[start:end].replace('continue;', 'return;').replace('pool->epoch', 'fp->nac_hold.epoch')
edit(drv, drv.read_text()[start:end], '')
anchor = 'void vdin_frame_write_ctrl_set(struct vdin_dev_s *devp,\n\t\t\t\tstruct vf_entry *vfe, bool rdma_en)\n{'
edit(drv, anchor, anchor + '''
    struct vf_pool *fp = devp->vfp;
    unsigned int i = vfe->vf.index;
    unsigned long flags;

    if (fp && READ_ONCE(fp->nac_hold.epoch) && rdma_en &&
        i < 10 && vfe == &fp->master[i]) {
        spin_lock_irqsave(&fp->wr_lock, flags);
        if (fp->nac_hold.burst[i].leased)
            pr_err("nac_burst_write_while_held epoch=%llu slot=%u\\n", fp->nac_hold.epoch, i);
        fp->nac_hold.burst[i].requested_ns = ktime_get_ns();
        spin_unlock_irqrestore(&fp->wr_lock, flags);
    }''')
# Preserve the raw address witness for reuse auditing, never use it as the
# delivered identity. A qualified IRQ is consumed by at most one descriptor.
source = drv.read_text()
a = source.index('                if (s->matches < 2)')
b = source.index('            spin_unlock_irqrestore(&fp->wr_lock, irqflags);', a)
edit(drv, source[a:b], '''                if (sts && base == after && s->returned_seq && !s->returned && s->turn) {
                    pr_info("nac_stream_rewrite epoch=%llu slot=%u old=%u new=%u base=%#x ns=%llu\\n",
                            pool->epoch, i, s->returned_seq, devp->stats.wr_done_irq_cnt,
                            base, ktime_get_ns());
                    s->returned_seq = 0;
                }
            }
            if (sts && fp->nac_hold.epoch == pool->epoch) {
                fp->nac_hold.done_ns = ktime_get_ns();
                fp->nac_hold.done_seq = devp->stats.wr_done_irq_cnt;
                for (i = 0; i < 10; i++)
                    vdin_queue_pair_locked(fp, i);
            }
''')
anchor = 'int vdin_nac_burst_op(const u64 id[4], bool release)\n{'
edit(drv, anchor, '''/* wr_lock protects the identity and both sides of the handoff. */
void vdin_queue_pair_locked(struct vf_pool *fp, unsigned int i)
{
    typeof(fp->nac_hold.burst[0]) *s = &fp->nac_hold.burst[i];
    u64 a = fp->nac_hold.done_ns, b = s->published_ns;
    unsigned int seq = fp->nac_hold.done_seq;
    if (!seq || seq == fp->nac_hold.delivered_seq || !a || !b || s->leased || s->returned ||
        !s->requested_ns || b <= s->requested_ns ||
        b - s->requested_ns < 70000000ULL || b - s->requested_ns > 100000000ULL ||
        (a > b ? a - b : b - a) > 2000000ULL)
        return;
    s->seq = seq;
    s->irq_ns = a;
    s->matches = 1;
''' + lease.replace('s->leased = true;', 'fp->nac_hold.delivered_seq = seq;\n                            s->leased = true;') + '''
}

''' + anchor)

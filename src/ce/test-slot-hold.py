"""Run the candidate's queue transitions against a minimal native-return fixture."""
from pathlib import Path
import subprocess
import sys
import tempfile

src = Path(sys.argv[1]).read_text()
code = r"""
#include <assert.h>
#include <stdbool.h>
#include <string.h>
typedef unsigned long long u64;
enum { VF_STATUS_WM, VF_STATUS_WL, VF_STATUS_RM, VF_STATUS_RL };
enum { VIDTYPE_VIU_422=1, VIDTYPE_COMPRESS=2, VDIN_VF_POOL_FREEZE=4 };
struct vframe_s {unsigned index,width,height,type; struct {u64 phy_addr;} canvas0_config[1];};
struct vf_entry {int status,list; struct vframe_s vf;};
struct vf_pool {
    unsigned size, wr_list_size, wr_mode_size,rd_mode_size,pool_flag;
    int wr_lock, wr_list;
    struct {u64 epoch,address; unsigned selections; struct vf_entry *entry;} nac_hold;
};
#define spin_lock_irqsave(l,f) do { assert(!*(l)); *(l)=1; (f)=0; } while(0)
#define spin_unlock_irqrestore(l,f) do { assert(*(l)); *(l)=0; (void)(f); } while(0)
#define pr_info(...) ((void)0)
static void list_add(int *elem,int *head){assert(!*elem);*elem=1;(void)head;}
static void vf_pool_put(struct vf_entry *e,int *head){list_add(&e->list,head);}
"""
code += src[src.index("static void release_slot_locked"):src.index("/* size: valid canvas quantity*/")]
code += """
static void put(struct vf_pool *p, struct vf_entry *master){
    unsigned long flags;
    struct vframe_s *vf=&master->vf;
    spin_lock_irqsave(&p->wr_lock, flags);
"""
begin = src.index("if (master->status == VF_STATUS_WL", src.index("/* normal vframe */", src.index("void receiver_vf_put")))
end = src.index("p->wr_list_size++;", begin) + len("p->wr_list_size++;")
code += src[begin:end].replace('if (vf_list_dbg & VDIN_VF_DBG_EN)', 'if (0)')
code += "\nspin_unlock_irqrestore(&p->wr_lock, flags);\n}\n"
begin = src.index("if (p->nac_hold.epoch) {", src.index("struct vf_entry *provider_vf_get"))
end = src.index("\n\t\t}", begin) + len("\n\t\t}")
code += "static void select_other(struct vf_pool *p){\n" + src[begin:end] + "\n}\n"
through_stop = "--through-stop" in sys.argv[2:]
code += r"""
int main(void) {
    struct vf_pool p={.size=10};
    struct vf_entry e={.status=VF_STATUS_RM,.vf={3,3840,2160,1,{{0x1000}}}};
    for(int scenario=0;scenario<4;scenario++){
        e.list=0; e.status=VF_STATUS_RM; p.wr_list_size=0; p.rd_mode_size=1;
        vdin_slot_hold_arm(&p,7,0x1000);
        for(int i=0;i<45;i++) select_other(&p);
        if(scenario==3)e.vf.canvas0_config[0].phy_addr++;
        put(&p,&e);
        assert(p.rd_mode_size==0 && e.status==VF_STATUS_WL);
        if(scenario==3){assert(e.list && !p.nac_hold.entry);break;}
        assert(!e.list && p.nac_hold.entry==&e && p.wr_list_size==0);
        put(&p,&e);
        assert(!e.list && p.rd_mode_size==0);
        for(int i=0;i<17;i++) select_other(&p);
        assert(!e.list && p.wr_list_size==0);
        if(scenario==0) {
            select_other(&p);
#ifdef THROUGH_STOP
            vdin_slot_hold_begin_stop(&p);
            for(int j=0;j<100;j++) select_other(&p);
            assert(!e.list && p.nac_hold.entry==&e && p.nac_hold.selections==63);
            assert(vdin_slot_hold_after_hw_close(&p,7,0x1000));
            assert(!vdin_slot_hold_after_hw_close(&p,7,0x1000));
#endif
        } else vdin_slot_hold_close(&p);
        assert(e.list && !p.nac_hold.epoch && !p.nac_hold.entry && p.wr_list_size==1);
        vdin_slot_hold_close(&p); select_other(&p);
        assert(p.wr_list_size==1);
    }
#ifdef THROUGH_STOP
    vdin_slot_hold_close(&p);
    e.list=0; e.status=VF_STATUS_RM; e.vf.canvas0_config[0].phy_addr=0x1000;
    p.wr_list_size=0; p.rd_mode_size=1;
    vdin_slot_hold_arm(&p,7,0x1000);
    for(int i=0;i<45;i++) select_other(&p);
    vdin_slot_hold_begin_stop(&p);
    put(&p,&e);
    assert(!p.nac_hold.entry && !p.nac_hold.epoch && p.wr_list_size==1);
    for(int which=0;which<3;which++){
        e.list=0; e.status=VF_STATUS_RM; p.wr_list_size=0; p.rd_mode_size=1;
        vdin_slot_hold_arm(&p,7,0x1000);
        for(int j=0;j<45;j++) select_other(&p);
        put(&p,&e);
        for(int j=0;j<(which==2?17:18);j++) select_other(&p);
        assert(!vdin_slot_hold_after_hw_close(&p,which==0?8:7,which==1?0x2000:0x1000));
        assert(p.wr_list_size==1 && !p.nac_hold.entry);
    }
#endif
}
"""
with tempfile.TemporaryDirectory() as tmp:
    f = Path(tmp) / "test.c"
    exe = f.with_suffix("")
    f.write_text(code)
    flags = ["-DTHROUGH_STOP"] if through_stop else []
    subprocess.run(["cc", *flags, "-std=gnu11", "-Wall", "-Werror", str(f), "-o", str(exe)], check=True)
    subprocess.run([str(exe)], check=True)
print("PASS: native return, duplicate PUT, close, exact address, single requeue",
      "through hardware close" if through_stop else "after 18 selections")

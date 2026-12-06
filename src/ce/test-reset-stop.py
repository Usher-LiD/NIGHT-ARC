"""Exercise the actual T7 fallback against stuck and stale register responses."""
from pathlib import Path
import subprocess
import tempfile

source = Path(__file__).with_name("reset-stop.inc").read_text()
fixture = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#define BIT(n) (1U << (n))
#define GENMASK(h,l) ((~0U >> (31-(h))) & (~0U << (l)))
#define READ_ONCE(x) (x)
#define pr_info(...) ((void)0)
typedef unsigned u32;
typedef uint64_t u64;
enum { VDIN_TOP_MISC=10, VDIN_WR_BADDR_LUMA, VDIN_WR_BADDR_CHROMA,
       VDIN_COM_CTRL0, VDIN_WR_CTRL, ARC_T7_WRARB_REQEN };
enum { VDIN_COMMON_INPUT_EN_BIT=4, VDIN_COMMON_INPUT_EN_WID=1,
       VDIN_SEL_BIT=0, VDIN_SEL_WID=4, WR_REQ_EN_BIT=8, WR_REQ_EN_WID=1,
       VDIN_HW_T7=7, VDIN_WORK_MD_NORMAL=1 };
struct slot {u64 mif_paddr;};
struct vdin_nac_ext_pool { unsigned num_slots,epoch; struct slot slots[1]; };
struct vdin_nac_binding { bool arc_cleared,arc_last,stop_entered,arc_reset_drained; };
#define VDIN_FLAG_DEC_STARTED 1
struct vdin_dev_s { struct vdin_nac_binding *nac_binding;
    struct vdin_nac_ext_pool *nac_ext_pool;
    struct hw { int hw_ver; } *dtdata;
    unsigned addr_offset,index,double_wr,afbce_mode,flags,work_mode; };
static bool arc_config_closed;
static unsigned regs[0x5000], jiffies, fault, pulses;
static unsigned msecs_to_jiffies(unsigned n) {return n;}
static bool time_before(unsigned a,unsigned b) {return a<b;}
static void usleep_range(int a,int b) { jiffies++; }
static void udelay(int n) {}
static unsigned rd(int o,int r) {return regs[r];}
static unsigned rd_bits(int o,int r,int p,int n) {return (regs[r]>>p)&((1u<<n)-1);}
static void wr_bits(int o,int r,int v,int p,int n) {
    if ((fault==9 && p==26) || (fault==10 && p==29)) return;
    unsigned mask=((1u<<n)-1)<<p;
    regs[r]=(regs[r]&~mask)|((v<<p)&mask);
    if (r==VDIN_TOP_MISC && v) {
        pulses++;
        if(p==29 && fault!=11) regs[VDIN_WR_BADDR_LUMA]=0;
        if(p==29 && fault==12) regs[VDIN_WR_CTRL]=BIT(8);
    }
}
static bool arc_dmc_idle(void) {return fault!=7 && !(fault==8 && pulses);}
"""
checks = r"""
#include <string.h>
int main(void) {
    for(fault=0;fault<=16;fault++) {
        struct vdin_nac_ext_pool p={1,1,{{0x10000}}};
        struct vdin_nac_binding b={true,false,true,false};
        struct hw hw={VDIN_HW_T7};
        struct vdin_dev_s d={&b,&p,&hw,0,0,0,0,1,VDIN_WORK_MD_NORMAL};
        memset(regs,0,sizeof(regs)); jiffies=pulses=0; arc_config_closed=true;
        regs[VDIN_WR_BADDR_LUMA]=0x1000; regs[ARC_T7_WRARB_REQEN]=1;
        regs[0x27ad]=0x70000;
        switch(fault) {
        case 1: regs[0x12c4]=4; break;
        case 2: regs[0x27a1]=8; break;
        case 3: regs[0x27ad]=~0U; break;
        case 4: regs[0x27ad]=0x60000; break;
        case 5: regs[0x1115]=2; break;
        case 6: regs[0x1116]=BIT(16); break;
        case 13: arc_config_closed=false; break;
        case 14: regs[ARC_T7_WRARB_REQEN]=0; break;
        case 15: regs[VDIN_WR_BADDR_CHROMA]=1; break;
        case 16: b.arc_last=true; break;
        }
        arc_t7_reset_stop(&d);
        assert(b.arc_reset_drained==(fault==0));
        if(fault==0) assert(pulses==2);
    }
}
"""
with tempfile.TemporaryDirectory() as temp:
    exe = Path(temp) / "reset-stop"
    subprocess.run(["cc", "-std=c99", "-x", "c", "-", "-o", exe],
                   input=fixture + source + checks, text=True, check=True)
    subprocess.run([exe], check=True)
print("PASS: T7 reset and 16 fail-closed or inapplicable cases")

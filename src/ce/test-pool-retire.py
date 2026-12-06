"""Exercise the candidate's actual final-release decision with injected failures."""
import subprocess
import tempfile
from pathlib import Path

source = Path(__file__).with_name("retire-pool.inc").read_text()
decision = source[source.index("static void arc_finish_stop"):]
fixture = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#define spin_lock_irqsave(l,f) ((void)0)
#define spin_unlock_irqrestore(l,f) ((void)0)
#define READ_ONCE(x) (x)
#define pr_info(...) ((void)0)
#define ARC_T7_WRARB_REQEN 0
struct vdin_nac_binding {
    bool arc_last, arc_cleared, arc_gpu, arc_mif, arc_display, arc_retired;
};
struct vdin_dev_s {
    struct vdin_nac_binding *nac_binding;
    unsigned nac_bridge_held_mask, nac_bridge_balanced_put_count,
             nac_bridge_lease_get_count, nac_bridge_mismatched_put_count;
};
static bool arc_config_closed, arc_gate_owned, gate, gate_stuck;
static int idle_sequence, idle_calls;
static unsigned rd(int off, int reg) { return gate; }
static bool arc_dmc_idle(void) { return (idle_sequence >> idle_calls++) & 1; }
static void vpu_vcbus_setb(int reg, int val, int bit, int len) {
    if (!gate_stuck) gate = val;
}
"""
checks = r"""
int main(void) {
    for (int fail = -1; fail < 13; fail++) {
        struct vdin_nac_binding b = {true,true,true,true,true,false};
        struct vdin_dev_s d = {&b,0,6,6,0};
        arc_config_closed = gate = true;
        arc_gate_owned = gate_stuck = false;
        idle_calls = 0;
        idle_sequence = 3;
        switch (fail) {
        case 0: b.arc_last=false; break;
        case 1: b.arc_cleared=false; break;
        case 2: b.arc_gpu=false; break;
        case 3: b.arc_mif=false; break;
        case 4: b.arc_display=false; break;
        case 5: d.nac_bridge_held_mask=1; break;
        case 6: d.nac_bridge_lease_get_count++; break;
        case 7: d.nac_bridge_mismatched_put_count++; break;
        case 8: arc_config_closed=false; break;
        case 9: gate=false; break;
        case 10: idle_sequence=2; break;
        case 11: gate_stuck=true; break;
        case 12: idle_sequence=1; break;
        }
        arc_finish_stop(&d);
        assert(b.arc_retired == (fail == -1));
        if (b.arc_retired) assert(arc_gate_owned && !gate && idle_calls == 2);
    }
}
"""
with tempfile.TemporaryDirectory() as directory:
    binary = Path(directory) / "test"
    subprocess.run(["cc", "-std=c99", "-x", "c", "-", "-o", binary],
                   input=fixture + decision + checks, text=True, check=True)
    subprocess.run([binary], check=True)
print("PASS: release and 13 independently failed stop conditions")

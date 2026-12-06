"""Replay the captured pending/current shape and reject inconsistent ownership."""
from pathlib import Path
import subprocess
import tempfile

source = Path(__file__).with_name("amvideo-stop.inc").read_text()
predicate = source[source.index("static bool arc_matches_receiver"):source.index("static bool arc_vd1_off")]
predicate += source[source.index("static bool arc_only_current"):source.index("static bool arc_stop_display")]
fixture = """
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#define DISPBUF_TO_PUT_MAX 6
struct vframe_s { unsigned int index; } pool[10], vf_local[3];
struct vframe_s *cur_dispbuf[3], *cur_rdma_buf[3], *dispbuf_to_put[3][6];
unsigned int dispbuf_to_put_num[3];
struct { struct vframe_s **dispbuf_mapping; } vd_layer[3];
struct arc_display_stop { void *provider; struct vframe_s **frames; unsigned int count;
                          bool (*owns_only)(void *, struct vframe_s *); void *owner; };
static bool only(void *held, struct vframe_s *vf) { return held == vf; }
"""
cases = """
int main(void)
{
    struct vframe_s *slots[] = { &pool[6], &pool[8] };
    struct arc_display_stop stop = { NULL, slots, 2, only, &pool[8] };
    cur_dispbuf[0] = cur_rdma_buf[0] = &pool[8];
    dispbuf_to_put_num[0] = 1;
    dispbuf_to_put[0][0] = &pool[6];
    vd_layer[0].dispbuf_mapping = &cur_dispbuf[0];
    assert(arc_matches_receiver(&stop));
    dispbuf_to_put[0][5] = &pool[3];
    assert(!arc_matches_receiver(&stop));
    dispbuf_to_put[0][5] = NULL;
    slots[0] = slots[1];
    assert(!arc_matches_receiver(&stop));
    slots[0] = &pool[5];
    assert(!arc_matches_receiver(&stop));
    slots[0] = &pool[6];
    vd_layer[2].dispbuf_mapping = &cur_dispbuf[0];
    assert(!arc_matches_receiver(&stop));
    vd_layer[2].dispbuf_mapping = NULL;
    cur_rdma_buf[0] = &pool[5];
    assert(!arc_matches_receiver(&stop));
    slots[0] = &pool[7];
    dispbuf_to_put[0][0] = &pool[7];
    cur_rdma_buf[0] = &pool[8];
    assert(!arc_only_current(&stop, &pool[8]));
    dispbuf_to_put[0][0] = NULL;
    dispbuf_to_put_num[0] = 0;
    assert(!arc_matches_receiver(&stop));
    assert(arc_only_current(&stop, &pool[8]));
    assert(!arc_only_current(&stop, &pool[7]));
    stop.owner = NULL;
    assert(!arc_only_current(&stop, &pool[8]));
    return 0;
}
"""
with tempfile.TemporaryDirectory() as directory:
    binary = Path(directory) / "test"
    subprocess.run(["cc", "-std=c99", "-Wall", "-Werror", "-x", "c", "-", "-o", binary],
                   input=fixture + predicate + cases, text=True, check=True)
    subprocess.run([binary], check=True)
print("PASS: slots 6/8 and 7/8, native pending PUT before recheck, stale current and ledger rejection")

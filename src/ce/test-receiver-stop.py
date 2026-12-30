"""Compile the candidate's metadata read paths against a deterministic host fixture."""
from pathlib import Path
import subprocess
import sys
import tempfile


def function(source, signature):
    start = source.index(signature)
    end = source.index("\n}", source.index("\n{", start))
    return source[start:end + 2]


driver_path, owner_path = map(Path, sys.argv[1:3])
driver, owner = driver_path.read_text(), owner_path.read_text()
ll422 = sys.argv[3:] == ["--ll422"]
header_path = driver_path.with_suffix(".h")
header = header_path.read_text() if header_path.exists() else ""
multires = "nac_pool_geometry_info" in header
code = r"""
#include <assert.h>
#include <errno.h>
#include <stdint.h>
#include <string.h>
#include <stdbool.h>
typedef uint32_t u32;
typedef uint64_t u64;
#define PAGE_SIZE 4096U
#define PAGE_ALIGN(x) (((x) + PAGE_SIZE - 1U) & ~(u64)(PAGE_SIZE - 1U))
#define VDIN_CANVAS_MAX_CNT 10
#define VDIN_HW_T7 7
#define VDIN_FLAG_DEC_STARTED 1
#define NAC_CORE_OWNER_SLOTS 10
#define NAC_CORE_OWNER_BYTES 20738048
#define VIDTYPE_VIU_422 1
#define VIDTYPE_COMPRESS 2
#define FULL_PACK_422_MODE 1
#define BITDEPTH_Y10 2
#define BITDEPTH_U10 4
#define BITDEPTH_V10 8
#define BIT(i) (1UL << (i))
#define READ_ONCE(v) (v)
#define ERR_PTR(e) ((void *)(intptr_t)(e))
#define spin_lock_irqsave(p,f) ((void)(p), (f)=0)
#define spin_unlock_irqrestore(p,f) ((void)(p), (void)(f))
struct nac_core_token {u64 epoch,allocation_id,slot_id,generation,frame_bytes,producer_done,gpu_read_allowed;};
struct vframe_s {unsigned index,width,height,type,bitdepth,plane_num,source_type,mem_sec,flag,type_ext;
    struct {unsigned long long phy_addr;unsigned block_mode,width,height;} canvas0_config[1];};
struct vdin_nac_bridge_desc {u64 epoch,allocation_id,slot_id,generation,frame_bytes,mif_paddr;};
struct vdin_nac_ext_pool {u64 epoch,num_slots,frame_bytes,stride_bytes,height;
    struct {u64 allocation_id,generation,mif_paddr,mapped_bytes;} slots[10];};
struct vdin_dev_s {struct {int hw_ver;} *dtdata;unsigned flags,double_wr,afbce_mode;
    struct {unsigned dv_flag,low_latency;} dv;
    struct {unsigned dolby_vision,low_latency,color_format,fps,hdcp_sts;} prop;
    struct {unsigned scan_mode;} *fmt_info_p;
    unsigned secure_en,mem_protected,format_convert,source_bitdepth,canvas_w,canvas_active_w,canvas_h;
    struct {bool stop_entered;} *nac_binding;unsigned long nac_bridge_held_mask;
    struct vdin_nac_ext_pool *nac_ext_pool;int nac_bridge_lock;
    struct vdin_nac_bridge_desc nac_bridge_held_desc[10];
    struct {struct {struct vframe_s vf;} *vfe;} nac_vfe[10];};
struct dma_buf {unsigned refs;};
struct nac_core_owner_pool {bool bound;u64 epoch,allocation_ids[10],generations[10],frame_bytes;
    struct dma_buf *uvm_dmabufs[10];};
static struct nac_core_owner_pool *nac_core_owner_active;
static struct vdin_dev_s *vdin_nac_ready_devp;
static int vdin_nac_lookup_lock,nac_core_lookup_lock;
static int vdin_nac_api_lock=1,nac_core_owner_lock=1;
static void mutex_lock(int *v){assert(*v==0);*v=1;}
static void mutex_unlock(int *v){assert(*v==1);*v=0;}
static bool dmabuf_is_uvm(struct dma_buf *b){return b!=0;}
static void get_dma_buf(struct dma_buf *b){++b->refs;}
"""
if multires:
    code += r"""
#define NAC_AMLY422_STRIDE 9600U
#define NAC_LL422_STRIDE 11520U
#define NAC_FRAME_HEIGHT 2160U
#define NAC_AMLY422_STRIDE_FOR(w) (((u32)(w) * 5U) / 2U)
#define NAC_LL422_STRIDE_FOR(w) ((u32)(w) * 3U)
#define NAC_FRAME_BYTES_FOR(stride, h) PAGE_ALIGN((u64)(stride) * (u64)(h))
#define TEST_MULTIRES 1
"""
    for name in ("nac_multires_dim_ok", "nac_pool_geometry_info"):
        code += function(header, "static inline bool " + name + "(") + "\n"
if ll422:
    code += r"""
#ifndef NAC_LL422_STRIDE
#define NAC_LL422_STRIDE 11520
#define NAC_FRAME_HEIGHT 2160
#endif
/* Mirror Linux kernel enum declarations (NOT #defines!) so #ifdef on enum names fails */
enum { TVIN_RGB444 = 0, TVIN_YUV422 = 1, TVIN_YUV444 = 2 };
enum { TVIN_SCAN_MODE_PROGRESSIVE = 1 };
enum { VDIN_FORMAT_CONVERT_YUV_YUV444 = 2, VDIN_FORMAT_CONVERT_RGB_RGB = 7 };
enum { VDIN_COLOR_DEEPS_8BIT = 8 };
#define VFRAME_FLAG_VIDEO_SECURE 4
#define VIDTYPE_EXT_VDIN_HDCP 8
#define VFRAME_SOURCE_TYPE_HDMI 3
#define VIDTYPE_VIU_444 0x4000
#define VIDTYPE_VIU_FIELD 0x2000
#define VIDTYPE_VIU_SINGLE_PLANE 0x1000
#define VIDTYPE_RGB_444 0x20000000U
#define BITDEPTH_Y8 0
#define BITDEPTH_U8 0
#define BITDEPTH_V8 0
#define TEST_LL422 1
"""
    for name in ("nac_ll422_signal", "nac_ll422_carrier", "nac_ll422_frame"):
        code += function(header, "static inline bool " + name + "(") + "\n"
code += function(driver, "int vdin_nac_bridge_borrow_token(")
code += "\n" + function(owner, "struct dma_buf *nac_core_owner_get_uvm(")
code += r"""
int main(void){
    struct vdin_dev_s d={0};
    struct vdin_nac_ext_pool p={.epoch=7,.num_slots=10,.frame_bytes=NAC_CORE_OWNER_BYTES,.stride_bytes=9600,.height=2160};
    struct nac_core_owner_pool o={.bound=true,.epoch=7,.frame_bytes=NAC_CORE_OWNER_BYTES};
    struct dma_buf b={.refs=1};
    typeof(*d.dtdata) caps={.hw_ver=VDIN_HW_T7};
    typeof(*d.nac_binding) binding={0};
    typeof(*d.nac_vfe[0].vfe) entry={0};
    struct vframe_s *vf=&entry.vf;
    struct nac_core_token token;
    d.dtdata=&caps; d.flags=VDIN_FLAG_DEC_STARTED; d.nac_ext_pool=&p;
    d.nac_binding=&binding; d.nac_vfe[0].vfe=&entry; d.nac_bridge_held_mask=1;
    d.nac_bridge_held_desc[0]=(struct vdin_nac_bridge_desc){7,99,0,1,NAC_CORE_OWNER_BYTES,0x123400000ULL};
    p.slots[0]=(typeof(p.slots[0])){99,1,0x123400000ULL,NAC_CORE_OWNER_BYTES};
    vf->type=1; vf->bitdepth=15; vf->plane_num=1; vf->width=3840; vf->height=2160;
    vf->canvas0_config[0]=(typeof(vf->canvas0_config[0])){0x123400000ULL,0,9600,2160};
    o.allocation_ids[0]=99; o.generations[0]=1; o.uvm_dmabufs[0]=&b;
    vdin_nac_ready_devp=&d; nac_core_owner_active=&o;
    assert(vdin_nac_bridge_borrow_token(vf,&token)==0);
    assert(!token.producer_done && !token.gpu_read_allowed);
    assert(nac_core_owner_get_uvm(&token)==&b && b.refs==2);
    ++token.epoch;
    assert(nac_core_owner_get_uvm(&token)==ERR_PTR(-ESTALE) && b.refs==2);
#ifdef TEST_MULTIRES
    {
        static const unsigned dims[3][2] = {{3840, 2160}, {2560, 1440}, {1920, 1080}};
        for (int idx = 0; idx < 3; ++idx) {
            u32 w = dims[idx][0], h = dims[idx][1];
            u32 s = NAC_AMLY422_STRIDE_FOR(w);
            u64 fb = NAC_FRAME_BYTES_FOR(s, h);
            p.stride_bytes = s; p.height = h; p.frame_bytes = fb;
            p.slots[0].mapped_bytes = fb;
            d.nac_bridge_held_desc[0].frame_bytes = fb;
            o.frame_bytes = fb;
            vf->width = w; vf->height = h;
            vf->canvas0_config[0].width = s; vf->canvas0_config[0].height = h;
            assert(vdin_nac_bridge_borrow_token(vf, &token) == 0);
            assert(nac_core_owner_get_uvm(&token) == &b);
            vf->width = (w == 3840) ? 1920 : 3840;
            assert(vdin_nac_bridge_borrow_token(vf, &token) < 0);
            vf->width = w;
        }
        p.stride_bytes = 9600; p.height = 2160; p.frame_bytes = NAC_CORE_OWNER_BYTES;
        p.slots[0].mapped_bytes = NAC_CORE_OWNER_BYTES;
        d.nac_bridge_held_desc[0].frame_bytes = NAC_CORE_OWNER_BYTES;
        o.frame_bytes = NAC_CORE_OWNER_BYTES;
        vf->width = 3840; vf->height = 2160;
        vf->canvas0_config[0].width = 9600; vf->canvas0_config[0].height = 2160;
    }
#endif
#ifdef TEST_LL422
    typeof(*d.fmt_info_p) fmt={.scan_mode=TVIN_SCAN_MODE_PROGRESSIVE};
    d.fmt_info_p=&fmt;
    d.dv.dv_flag=d.dv.low_latency=d.prop.dolby_vision=d.prop.low_latency=1;
    d.prop.color_format=TVIN_YUV422; d.prop.fps=24;
    d.format_convert=VDIN_FORMAT_CONVERT_YUV_YUV444; d.source_bitdepth=8;
    d.canvas_w=d.canvas_active_w=11520; d.canvas_h=2160;
    vf->source_type=VFRAME_SOURCE_TYPE_HDMI; vf->type=0x7000; vf->bitdepth=0;
    assert(vdin_nac_bridge_borrow_token(vf,&token)<0);
    p.stride_bytes=vf->canvas0_config[0].width=11520;
    p.frame_bytes=p.slots[0].mapped_bytes=d.nac_bridge_held_desc[0].frame_bytes=24883200;
    assert(vdin_nac_bridge_borrow_token(vf,&token)==0);
    assert(nac_core_owner_get_uvm(&token)==ERR_PTR(-ESTALE));
    o.frame_bytes=p.frame_bytes;
    assert(nac_core_owner_get_uvm(&token)==&b);
    #define REJECT(field,value) do { typeof(field) saved=(field); (field)=(value); \
        assert(vdin_nac_bridge_borrow_token(vf,&token)<0 && !token.epoch); (field)=saved; } while (0)
    REJECT(d.prop.hdcp_sts,1); REJECT(vf->mem_sec,1); REJECT(vf->type_ext,VIDTYPE_EXT_VDIN_HDCP);
    REJECT(d.dv.low_latency,0); REJECT(d.prop.dolby_vision,0); REJECT(d.prop.fps,60);
    REJECT(vf->type,VIDTYPE_VIU_422); REJECT(vf->bitdepth,15); REJECT(vf->plane_num,2);
    REJECT(d.source_bitdepth,10); REJECT(d.canvas_active_w,9600); REJECT(d.double_wr,1);
    REJECT(vf->canvas0_config[0].width,9600); REJECT(p.slots[0].mapped_bytes,20738048);
#ifdef TEST_MULTIRES
    {
        static const unsigned fps_ok[] = {23, 24, 25, 29, 30};
        for (int f = 0; f < 5; ++f) {
            d.prop.fps = fps_ok[f];
            assert(vdin_nac_bridge_borrow_token(vf, &token) == 0);
        }
        d.prop.fps = 60;
        assert(vdin_nac_bridge_borrow_token(vf, &token) < 0);
        d.prop.fps = 24;
        static const unsigned dims[3][2] = {{3840, 2160}, {2560, 1440}, {1920, 1080}};
        for (int idx = 0; idx < 3; ++idx) {
            u32 w = dims[idx][0], h = dims[idx][1];
            u32 s = NAC_LL422_STRIDE_FOR(w);
            u64 fb = NAC_FRAME_BYTES_FOR(s, h);
            p.stride_bytes = s; p.height = h; p.frame_bytes = fb;
            p.slots[0].mapped_bytes = fb;
            d.nac_bridge_held_desc[0].frame_bytes = fb;
            o.frame_bytes = fb;
            d.canvas_w = d.canvas_active_w = s; d.canvas_h = h;
            vf->width = w; vf->height = h;
            vf->canvas0_config[0].width = s; vf->canvas0_config[0].height = h;
            assert(vdin_nac_bridge_borrow_token(vf, &token) == 0);
            assert(nac_core_owner_get_uvm(&token) == &b);
            /* Verify Standard ("TV-Led") 0-RGB and 2-YUV444 tunnel admission under real C enums */
            d.dv.low_latency = 0; d.prop.low_latency = 0;
            d.prop.color_format = TVIN_RGB444;
            d.format_convert = VDIN_FORMAT_CONVERT_RGB_RGB;
            vf->type = VIDTYPE_RGB_444 | VIDTYPE_VIU_FIELD | VIDTYPE_VIU_SINGLE_PLANE;
            assert(nac_ll422_signal(&d) && nac_ll422_carrier(&d) && nac_ll422_frame(&d, vf));
            assert(vdin_nac_bridge_borrow_token(vf, &token) == 0);
            /* Mismatched format_convert or vf->type on TV-Led RGB must reject */
            d.format_convert = VDIN_FORMAT_CONVERT_YUV_YUV444;
            assert(vdin_nac_bridge_borrow_token(vf, &token) < 0);
            d.format_convert = VDIN_FORMAT_CONVERT_RGB_RGB;
            vf->type = VIDTYPE_VIU_444 | VIDTYPE_VIU_FIELD | VIDTYPE_VIU_SINGLE_PLANE;
            assert(vdin_nac_bridge_borrow_token(vf, &token) < 0);
            /* TV-Led 2-YUV444 tunnel admission */
            d.prop.color_format = TVIN_YUV444;
            d.format_convert = VDIN_FORMAT_CONVERT_YUV_YUV444;
            assert(nac_ll422_signal(&d) && nac_ll422_carrier(&d) && nac_ll422_frame(&d, vf));
            assert(vdin_nac_bridge_borrow_token(vf, &token) == 0);
            /* Restore LLDV state for next iteration */
            d.dv.low_latency = 1; d.prop.low_latency = 1;
            d.prop.color_format = TVIN_YUV422;
            d.format_convert = VDIN_FORMAT_CONVERT_YUV_YUV444;
            vf->type = 0x7000;
        }
    }
#endif
#endif
    binding.stop_entered=true;
    assert(vdin_nac_bridge_borrow_token(vf,&token)==-ESHUTDOWN && !token.epoch);
    assert(d.nac_bridge_held_mask==1);
    vdin_nac_ready_devp=0;
    assert(vdin_nac_bridge_borrow_token(vf,&token)==-ENODEV);
    assert(vdin_nac_api_lock && nac_core_owner_lock);
    assert(!vdin_nac_lookup_lock && !nac_core_lookup_lock);
    return 0;
}
"""
with tempfile.TemporaryDirectory() as tmp:
    src = Path(tmp) / "receiver.c"
    binary = Path(tmp) / "receiver"
    src.write_text(code)
    subprocess.run(["cc", "-std=gnu11", "-Wall", "-Werror", str(src), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print("PASS: control locks held, metadata borrow, UVM reference, stale epoch, stop, withdrawal")

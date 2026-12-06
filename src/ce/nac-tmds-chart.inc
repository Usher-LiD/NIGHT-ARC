/* T7 bench image only. One fixed-size sample of an unprotected static chart. */
#include <linux/completion.h>
#include <linux/vmalloc.h>
#include <linux/amlogic/media/codec_mm/codec_mm.h>

/* One VIC 93 frame plus several lines. No address or length from userspace. */
#ifdef NAC_LL444_AFBCE
/* VIC 93, 12-bpc 444: 8250 TMDS character periods/line; one raster + 4 lines. */
#define NAC_TMDS_WORDS 18595504U
#else
#define NAC_TMDS_WORDS 12408000U
#endif
#define NAC_TMDS_BYTES (4U * NAC_TMDS_WORDS)
#define NAC_TMDS_ALLOC (PAGE_ALIGN(NAC_TMDS_BYTES) + PAGE_SIZE)
#define NAC_TMDS_IRQS (BIT(25) | BIT(26))
static DEFINE_MUTEX(nac_wire_lock);
static DEFINE_SPINLOCK(nac_emp_lock);
static DECLARE_COMPLETION(nac_wire_done);
static bool nac_emp_owned, nac_wire_armed, nac_wire_invalid;
static atomic_t nac_wire_faults = ATOMIC_INIT(0);

static u32 nac_wire_status(u8 p)
{
	return (p != READ_ONCE(rx_info.main_port) ? BIT(0) : 0) |
		(READ_ONCE(rx[p].state) != FSM_SIG_READY ? BIT(1) : 0) |
		(READ_ONCE(rx[p].hdcp.hdcp_version) ? BIT(2) : 0) |
		(rx_get_hdcp_auth_sts(p) ? BIT(3) : 0) |
		(hdmirx_rd_cor(CP2PAX_AUTH_STAT_HDCP2X_IVCRX, p) & 1 ? BIT(4) : 0) |
		(hdmirx_rd_cor(RX_HDCP_STATUS_PWD_IVCRX, p) & 1 ? BIT(5) : 0) |
		(hdmirx_rd_cor(RX_HDCP_STAT_HDCP1X_IVCRX, p) & 0x30 ? BIT(6) : 0);
}

#ifdef NAC_SDR12_LOOP
extern bool nac_sdr12_recent_fixture(void);
#endif
static bool nac_wire_chart(u8 p)
{
	return !nac_wire_status(p) && rx[p].cur.hactive == 3840 &&
		rx[p].cur.vactive == 2160 &&
#ifdef NAC_LL444_AFBCE
		rx[p].cur.colorspace == E_COLOR_YUV444 && rx[p].cur.colordepth == 12 &&
		!rx[p].cur.interlaced &&
#else
		rx[p].cur.colorspace == E_COLOR_YUV422 &&
#endif
#ifdef NAC_SDR12_LOOP
		nac_sdr12_recent_fixture() && !rx[p].cur.interlaced &&
		rx[p].cur.htotal == 5500 && rx[p].cur.vtotal == 2250 &&
		!rx[p].vs_info_details.dolby_vision_flag && !rx[p].vs_info_details.hdr10plus &&
		rx[p].cur.colorimetry == 3 && rx[p].cur.ext_colorimetry == 6;
#else
		rx[p].vs_info_details.low_latency &&
		rx[p].vs_info_details.dolby_vision_flag;
#endif
}

/* Check live protection on receiver interrupts, including the terminal one. */
void nac_wire_check_irq(u8 p)
{
	if (READ_ONCE(nac_wire_armed))
		atomic_or(nac_wire_status(p), &nac_wire_faults);
}

static bool nac_wire_terminal(u8 p)
{
	if (!READ_ONCE(nac_emp_owned))
		return false;
	if (READ_ONCE(nac_wire_armed)) {
		hdmirx_wr_top_common(TOP_EMP_CNTL_1, 2);
		complete(&nac_wire_done);
	}
	return true;
}

static bool nac_wire_idle(void)
{
	unsigned long until = jiffies + msecs_to_jiffies(160);
	do {
		if (!(hdmirx_rd_top_common(TOP_EMP_STAT_0) & 0x7fffffff) &&
		    !hdmirx_rd_top_common(TOP_EMP_STAT_1))
			return true;
		usleep_range(250, 500);
	} while (time_before(jiffies, until));
	return false;
}

static void nac_wire_mask(u8 p, u32 bits)
{
	u32 mask = hdmirx_rd_top(TOP_INTR_MASKN, p);
	hdmirx_wr_top(TOP_INTR_MASKN, (mask & ~NAC_TMDS_IRQS) |
		      (bits & NAC_TMDS_IRQS), p);
}

static int nac_wire_open(struct inode *inode, struct file *file)
{
	static const u32 regs[] = { TOP_EMP_DDR_START_A, TOP_EMP_DDR_START_B,
		TOP_EMP_CNTMAX, TOP_EMP_CNTL_0 };
	u32 saved[ARRAY_SIZE(regs)], ctl, mask, addr, err, faults;
	bool terminal, end_chart;
	unsigned long flags;
	void *snapshot = NULL, *dma_buf = NULL;
	struct codec_mm_s *mem = NULL;
	struct page *first;
	bool mapped = false;
	dma_addr_t dma;
	u8 p = READ_ONCE(rx_info.main_port);
	unsigned int irq, i;
	int ret = -EAGAIN;

	if (!capable(CAP_SYS_ADMIN) || rx_info.chip_id != CHIP_ID_T7 ||
	    !rx_info.hdmirx_dev || p >= ARRAY_SIZE(rx))
		return -EACCES;
	if (!mutex_trylock(&nac_wire_lock))
		return -EBUSY;
	if (READ_ONCE(nac_emp_owned) || !nac_wire_chart(p))
		goto out;
	irq = rx_info.hdmirx_dev->irq[0];
	if (!irq)
		goto out;
	ret = -ENOMEM;
	snapshot = vmalloc(NAC_TMDS_BYTES);
	if (!snapshot)
		goto out;
	/* Extra page is a guard against an unexpected terminal burst. */
	mem = codec_mm_alloc("nac_tmds", NAC_TMDS_ALLOC, PAGE_SHIFT,
			     CODEC_MM_FLAGS_CMA_FIRST | CODEC_MM_FLAGS_CMA | CODEC_MM_FLAGS_DMA_CPU);
	if (!mem || mem->from_flags != AMPORTS_MEM_FLAGS_FROM_GET_FROM_CMA ||
	    mem->buffer_size < NAC_TMDS_ALLOC)
		goto out;
	first = phys_to_page(mem->phy_addr);
	if (PageHighMem(first) || !page_address(first))
		goto out;
	dma_buf = page_address(first);
	memset(dma_buf, 0xff, NAC_TMDS_BYTES);
	memset(dma_buf + NAC_TMDS_BYTES, 0xa5, PAGE_SIZE);
	dma = dma_map_page(hdmirx_dev, first, 0, NAC_TMDS_ALLOC, DMA_BIDIRECTIONAL);
	if (dma_mapping_error(hdmirx_dev, dma))
		goto out;
	mapped = true;
	ret = -ERANGE;
	if (!IS_ALIGNED(dma, 64) || ((u64)dma + NAC_TMDS_BYTES + PAGE_SIZE) > BIT_ULL(34))
		goto out;
	addr = dma >> 2;
	dma_wmb();
	spin_lock_irqsave(&nac_emp_lock, flags);
	ctl = hdmirx_rd_top_common(TOP_EMP_CNTL_1);
	if ((ctl & 2) || !nac_wire_chart(p)) {
		spin_unlock_irqrestore(&nac_emp_lock, flags);
		ret = -EAGAIN;
		goto out;
	}
	WRITE_ONCE(nac_wire_invalid, false);
	atomic_set(&nac_wire_faults, 0);
	WRITE_ONCE(nac_emp_owned, true);
	for (i = 0; i < ARRAY_SIZE(regs); i++)
		saved[i] = hdmirx_rd_top_common(regs[i]);
	mask = hdmirx_rd_top(TOP_INTR_MASKN, p);
	nac_wire_mask(p, 0);
	hdmirx_wr_top_common(TOP_EMP_CNTL_1, ctl & ~1U);
	spin_unlock_irqrestore(&nac_emp_lock, flags);
	synchronize_irq(irq);
	if (!nac_wire_idle()) {
		ret = -EBUSY;
		goto restore_emp;
	}
	hdmirx_wr_top_common(TOP_EMP_DDR_START_A, addr);
	hdmirx_wr_top_common(TOP_EMP_DDR_START_B, addr);
	hdmirx_wr_top_common(TOP_EMP_CNTMAX, NAC_TMDS_WORDS - 1);
	hdmirx_wr_top_common(TOP_EMP_CNTL_0, 0);
	hdmirx_wr_top_common(TOP_EMP_CNTL_1, 2);
	ret = -EIO;
	if (hdmirx_rd_top_common(TOP_EMP_DDR_START_A) != addr ||
	    hdmirx_rd_top_common(TOP_EMP_DDR_START_B) != addr ||
	    hdmirx_rd_top_common(TOP_EMP_CNTMAX) != NAC_TMDS_WORDS - 1 ||
	    hdmirx_rd_top_common(TOP_EMP_CNTL_1) != 2 ||
	    (hdmirx_rd_top_common(TOP_EMP_ERR_STAT) & 0x3ff))
		goto restore_emp;
	disable_irq(irq);
	hdmirx_wr_top(TOP_INTR_STAT_CLR, NAC_TMDS_IRQS, p);
	reinit_completion(&nac_wire_done);
	WRITE_ONCE(nac_wire_armed, true);
	nac_wire_mask(p, BIT(26));
	faults = nac_wire_status(p);
	atomic_or(faults, &nac_wire_faults);
	if (!faults)
		hdmirx_wr_top_common(TOP_EMP_CNTL_1, 3);
	else
		WRITE_ONCE(nac_wire_invalid, true);
	enable_irq(irq);
	terminal = wait_for_completion_timeout(&nac_wire_done, msecs_to_jiffies(350)) != 0;
	ret = terminal ? 0 : -ETIMEDOUT;
	hdmirx_wr_top_common(TOP_EMP_CNTL_1, 2);
	nac_wire_mask(p, 0);
	synchronize_irq(irq);
	WRITE_ONCE(nac_wire_armed, false);
	if (!nac_wire_idle()) {
		pr_err("nac_tmds: drain timeout, buffer pinned until reboot\n");
		dma_buf = NULL;
		mem = NULL;
		mapped = false;
		ret = -EBUSY;
		goto out;
	}
	err = hdmirx_rd_top_common(TOP_EMP_ERR_STAT) & 0x3ff;
	dma_sync_single_for_cpu(hdmirx_dev, dma, NAC_TMDS_ALLOC, DMA_BIDIRECTIONAL);
	dma_rmb();
	if (err || memchr_inv(dma_buf + NAC_TMDS_BYTES, 0xa5, PAGE_SIZE))
		ret = -EIO;
	faults = atomic_read(&nac_wire_faults) | nac_wire_status(p);
	end_chart = nac_wire_chart(p);
	if (faults)
		ret = -EACCES;
	if (READ_ONCE(nac_wire_invalid))
		ret = -EAGAIN;
	pr_info("nac_tmds:v2 words=%u terminal=%d errors=%x flags=%x competing=%d ll_before_emp_restore=%d result=%d\n",
		NAC_TMDS_WORDS, terminal, err, faults, READ_ONCE(nac_wire_invalid), end_chart, ret);
restore_emp:
	spin_lock_irqsave(&nac_emp_lock, flags);
	hdmirx_wr_top(TOP_INTR_STAT_CLR, NAC_TMDS_IRQS, p);
	for (i = 0; i < ARRAY_SIZE(regs); i++)
		hdmirx_wr_top_common(regs[i], saved[i]);
	for (i = 0; i < ARRAY_SIZE(regs); i++) {
		if (hdmirx_rd_top_common(regs[i]) != saved[i]) {
			ret = -EIO;
			dma_buf = NULL;
			mem = NULL;
			mapped = false;
			pr_err("nac_tmds: EMP restore mismatch, pinned until reboot\n");
			break;
		}
	}
	if (dma_buf) {
		hdmirx_wr_top_common(TOP_EMP_CNTL_1, ctl);
		nac_wire_mask(p, mask);
		if (READ_ONCE(nac_wire_invalid))
			ret = -EAGAIN;
		WRITE_ONCE(nac_emp_owned, false);
	}
	spin_unlock_irqrestore(&nac_emp_lock, flags);
	/* The VSIF decoder temporarily loses its DDR input while recording TMDS.
	 * Verify the same format after giving EMP back. Protection stays mandatory. */
	if (!ret) {
		unsigned long until = jiffies + msecs_to_jiffies(300);
		do {
			if (nac_wire_status(p)) {
				ret = -EACCES;
				break;
			}
			if (nac_wire_chart(p))
				break;
			usleep_range(1000, 2000);
		} while (time_before(jiffies, until));
		if (!ret && !nac_wire_chart(p))
			ret = -EAGAIN;
		pr_info("nac_tmds: EMP restored ctl=%x mask=%x result=%d\n",
			hdmirx_rd_top_common(TOP_EMP_CNTL_1),
			hdmirx_rd_top(TOP_INTR_MASKN,p) & NAC_TMDS_IRQS, ret);
	}
	if (!ret) {
		memcpy(snapshot, dma_buf, NAC_TMDS_BYTES);
		file->private_data = snapshot;
		snapshot = NULL;
	}
out:
	if (mapped)
		dma_unmap_page(hdmirx_dev, dma, NAC_TMDS_ALLOC, DMA_BIDIRECTIONAL);
	if (mem)
		codec_mm_release(mem, "nac_tmds");
	vfree(snapshot);
	mutex_unlock(&nac_wire_lock);
	return ret;
}

static ssize_t nac_wire_read(struct file *file, char __user *buf, size_t len, loff_t *off)
{
	return simple_read_from_buffer(buf, len, off, file->private_data, NAC_TMDS_BYTES);
}

static int nac_wire_close(struct inode *inode, struct file *file)
{
	vfree(file->private_data);
	return 0;
}

const struct file_operations nac_wire_fops = {
	.owner = THIS_MODULE, .open = nac_wire_open, .read = nac_wire_read,
	.release = nac_wire_close, .llseek = no_llseek,
};

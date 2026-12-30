// SPDX-License-Identifier: GPL-2.0
/*
 * nac-rpu-spy: NIGHT ARC Live & Offline Standard ("TV-Led") Dolby Vision RPU
 * Diagnostic Inspector.
 *
 * Modes:
 *   nac-rpu-spy                        Read live /sys/class/amvecm/nac_rpu_status & nac_rpu_raw
 *   nac-rpu-spy --payload <file.bin>   Parse a raw DM payload binary file
 *   nac-rpu-spy --top <file.bin> W H   Extract & parse from captured top tunnel lines
 */
#include <errno.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../nac_dvmeta.h"

static double pq12_to_nits(u16 code)
{
	const double m1 = 2610.0 / 16384.0;
	const double m2 = 2523.0 / 4096.0 * 128.0;
	const double c1 = 3424.0 / 4096.0;
	const double c2 = 2413.0 / 4096.0 * 32.0;
	const double c3 = 2392.0 / 4096.0 * 32.0;
	double e = (double)code / 4095.0;
	double p, num;

	if (e <= 0.0)
		return 0.0;
	p = pow(e, 1.0 / m2);
	num = (p > c1) ? (p - c1) : 0.0;
	return 10000.0 * pow(num / (c2 - c3 * p), 1.0 / m1);
}

static size_t read_whole_file(const char *path, u8 *buf, size_t cap)
{
	FILE *f = fopen(path, "rb");
	size_t n;

	if (!f)
		return 0;
	n = fread(buf, 1, cap, f);
	fclose(f);
	return n;
}

static void print_parsed(const struct nac_dvm_meta *m)
{
	static const char * const cs_names[4] = { "YCbCr", "RGB", "IPT", "Reserved" };
	s32 in_q10[9], pre_q10[3], gmut_q11[9];
	unsigned int i;

	nac_dvm_vpp_matrices(m, in_q10, pre_q10, gmut_q11);
	printf("rpu_bytes=%u cm=CMv%u.%u signal_cs=%u(%s) bit_depth=%u full_range=%u\n",
	       m->raw_size, m->cm_version / 10U, m->cm_version % 10U,
	       m->signal_color_space, cs_names[m->signal_color_space & 3U],
	       m->signal_bit_depth, m->signal_full_range);
	printf("source_pq=[%u..%u] (%.4f..%.1f cd/m2) shot_hash=0x%016llx\n",
	       m->source_min_pq, m->source_max_pq,
	       pq12_to_nits(m->source_min_pq), pq12_to_nits(m->source_max_pq),
	       (unsigned long long)m->shot_hash);
	printf("L1_raw=[%u, %u, %u] L3_has=%u eff_PQ=[%u, %u, %u] (min=%.4f peak=%.1f avg=%.2f cd/m2)\n",
	       m->l1_min, m->l1_max, m->l1_avg, m->has_l3,
	       m->eff_min, m->eff_max, m->eff_avg,
	       pq12_to_nits(m->eff_min), pq12_to_nits(m->eff_max), pq12_to_nits(m->eff_avg));
	printf("VPP_ipt_pre_q10=[%d, %d, %d] VPP_ipt_in_q10=[%d,%d,%d; %d,%d,%d; %d,%d,%d]\n",
	       pre_q10[0], pre_q10[1], pre_q10[2],
	       in_q10[0], in_q10[1], in_q10[2],
	       in_q10[3], in_q10[4], in_q10[5],
	       in_q10[6], in_q10[7], in_q10[8]);
	printf("VPP_lms2rgb_q11=[%d,%d,%d; %d,%d,%d; %d,%d,%d]\n",
	       gmut_q11[0], gmut_q11[1], gmut_q11[2],
	       gmut_q11[3], gmut_q11[4], gmut_q11[5],
	       gmut_q11[6], gmut_q11[7], gmut_q11[8]);
	if (m->has_l5)
		printf("L5_bars=[L=%u, R=%u, T=%u, B=%u]\n",
		       m->l5_left, m->l5_right, m->l5_top, m->l5_bottom);
	for (i = 0; i < m->num_l2; i++)
		printf("L2[%u]: target=%u(%.0f cd/m2) slope=%u off=%u pow=%u cw=%u sat=%u\n",
		       i, m->l2[i][0], pq12_to_nits(m->l2[i][0]),
		       m->l2[i][1], m->l2[i][2], m->l2[i][3], m->l2[i][4], m->l2[i][5]);
	for (i = 0; i < m->num_l8; i++)
		printf("L8[%u]: idx=%u slope=%u off=%u pow=%u cw=%u sat=%u mid=%u clip=%u\n",
		       i, m->l8[i][0], m->l8[i][1], m->l8[i][2], m->l8[i][3],
		       m->l8[i][4], m->l8[i][5], m->l8[i][6], m->l8[i][7]);
}

int main(int argc, char **argv)
{
	struct nac_dvm_meta m;
	u8 raw[NAC_DVM_MAX_PAYLOAD];

	if (argc == 3 && !strcmp(argv[1], "--payload")) {
		size_t n = read_whole_file(argv[2], raw, sizeof(raw));

		if (!n || nac_dvm_parse(raw, (u32)n, &m) != 0) {
			fprintf(stderr, "nac-rpu-spy: invalid payload %s (%zu bytes)\n", argv[2], n);
			return 1;
		}
		print_parsed(&m);
		return 0;
	}
	if (argc == 5 && !strcmp(argv[1], "--top")) {
		u32 w = (u32)strtoul(argv[3], NULL, 10);
		u32 h = (u32)strtoul(argv[4], NULL, 10);
		u32 lines = nac_dvm_meta_rows(w);
		size_t stride = (size_t)w * 3U;
		size_t max_bytes = stride * lines;
		u8 *buf = malloc(max_bytes ? max_bytes : 1U);
		u32 mpos = NAC_DVM_M_PARITY;
		u32 avail_lines;
		size_t got;
		int r;

		if (!buf || !stride) {
			free(buf);
			return 1;
		}
		got = read_whole_file(argv[2], buf, max_bytes);
		avail_lines = (u32)(got / stride);
		if (!avail_lines) {
			fprintf(stderr, "nac-rpu-spy: short top buffer (%zu < %zu)\n", got, stride);
			free(buf);
			return 1;
		}
		if (avail_lines < h)
			h = avail_lines;
		r = nac_dvm_extract_and_parse(buf, (u32)stride, w, h, &mpos, raw, sizeof(raw), &m);
		free(buf);
		if (r <= 0) {
			fprintf(stderr, "nac-rpu-spy: extract failed (%d)\n", r);
			return 2;
		}
		printf("extract_ok=1 mpos=%u\n", mpos);
		print_parsed(&m);
		return 0;
	}

	{
		char status_txt[4096];
		size_t sn = read_whole_file("/sys/class/amvecm/nac_rpu_status",
					    (u8 *)status_txt, sizeof(status_txt) - 1U);
		size_t rn = read_whole_file("/sys/class/amvecm/nac_rpu_raw", raw, sizeof(raw));

		if (sn > 0) {
			status_txt[sn] = '\0';
			fputs(status_txt, stdout);
		} else {
			printf("nac_rpu_status: unavailable (%s)\n", strerror(errno));
		}
		if (rn >= 71U && nac_dvm_parse(raw, (u32)rn, &m) == 0) {
			puts("--- parsed live RPU ---");
			print_parsed(&m);
		}
	}
	return 0;
}

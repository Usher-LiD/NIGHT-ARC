/* Included by the pinned V13D1 follow controller after v13c1_acquire(). */
#define NAC_ARM_STATE "/sys/class/vdin/vdin0/nac_mif_arm"

static unsigned long long capture_epoch;
#define NAC_CAPTURE_BIND "/sys/kernel/debug/nac_core/capture_bind"
static bool capture_armed;
static bool capture_current;

struct capture_state {
    unsigned active, armed, attempted, started, gpu;
    unsigned long long epoch, arm_epoch;
};

static int capture_state_read(struct capture_state *s)
{
    FILE *fp = fopen(NAC_ARM_STATE, "r");
    if (!fp) return -1;
    int n = fscanf(fp, "active=%u epoch=%llu armed=%u arm_epoch=%llu "
                   "attempted=%u writer_started=%u gpu_read=%u",
                   &s->active, &s->epoch, &s->armed, &s->arm_epoch,
                   &s->attempted, &s->started, &s->gpu);
    fclose(fp);
    return n == 7 ? 0 : -1;
}

static int nac_mapping_dim_ok(int h, int v)
{
    return (h == 3840 && v == 2160) ||
           (h == 2560 && v == 1440) ||
           (h == 1920 && v == 1080);
}

static int capture_signal_ok(const rx_info *r, const struct tvin_info_s *info)
{
    int prof = v13c1_profile(r);
    if ((prof != 2 && prof != 4) ||
        !nac_mapping_dim_ok(r->h, r->v) ||
        r->rate100 < 2390 || r->rate100 > 3005 ||
        info->status != TVIN_SIG_STATUS_STABLE || !r->rx_yuv422)
        return 0;
    /* Current-film run measures the writer geometry. The HDMI RX depth
     * register does not establish the number of meaningful sample bits. */
    return r->depth == 10 || (capture_current && r->depth == 8);
}

static int capture_prepare(v13c1_session *s)
{
    rx_info r = {0};
    struct tvin_info_s info = {0};
    struct capture_state state = {0};
    unsigned width = 3840U, height = 2160U;

    /* G_SIG_INFO requires DEC_OPENED. Probe in a separate frontend session,
     * without starting a writer, then close it before binding or arming. */
    if (!getenv("NIGHT_ARC_FILM_ENTRY")) {
        if (v13c1_acquire(s, &r, &info, 2)) return -1;
        if (!capture_signal_ok(&r, &info)) {
            fprintf(stderr, "NAC_PROBE_REJECTED depth=%d cfmt=%u status=%u\n",
                    r.depth, (unsigned)info.cfmt, (unsigned)info.status);
            return -1;
        }
        width = (unsigned)r.h;
        height = (unsigned)r.v;
        printf("NAC_RX_OBSERVED rx422=%d rx_depth=%d sig_cfmt=%u frame_fmt=%u\n",
               r.rx_yuv422, r.depth, (unsigned)info.cfmt, (unsigned)info.fmt);
        if (v13c1_teardown(s) || stop_requested) return -1;
    } else {
        int env_w = 0, env_h = 0;
        if (nac_parse_env_int("NAC_FRAME_WIDTH", 640, 4096, &env_w) == 0 &&
            nac_parse_env_int("NAC_FRAME_HEIGHT", 480, 2160, &env_h) == 0 &&
            nac_mapping_dim_ok(env_w, env_h)) {
            width = (unsigned)env_w;
            height = (unsigned)env_h;
        } else if (read_rx_info(&r, false) == 0 && nac_mapping_dim_ok(r.h, r.v)) {
            width = (unsigned)r.h;
            height = (unsigned)r.v;
        }
    }
    /* Keep the character file open across frontend OPEN, START and CLOSE.
     * Kernel .release owns cancellation even if the process is killed. */
    s->vfd = open(VDIN, O_RDWR | O_CLOEXEC);
    if (s->vfd < 0) return -1;
    char cmd[128];
    snprintf(cmd, sizeof(cmd), "%d %llu %u %u\n", s->vfd, capture_epoch, width, height);
    if (v13c1_write_one(NAC_CAPTURE_BIND, cmd)) {
        perror("NAC_CAPTURE_BIND");
        return -1;
    }
    capture_armed = true;
    if (capture_state_read(&state) || !state.active || state.epoch != capture_epoch ||
        state.arm_epoch != capture_epoch || !state.armed || state.attempted ||
        state.started || state.gpu)
        return -1;
    return 0;
}

static int capture_verify_started(void)
{
    struct capture_state s = {0};
    return capture_state_read(&s) == 0 && s.active && s.epoch == capture_epoch &&
           !s.armed && !s.arm_epoch && s.attempted && s.started && !s.gpu ? 0 : -1;
}

static int capture_cleanup(void)
{
    struct capture_state s = {0};
    if (!capture_armed) return 0;
    if (capture_state_read(&s)) return -1;
    /* Teardown has already dropped the VDIN file. A never-started pool
     * disappears. An attempted pool remains pinned, disarmed and stopped. */
    if (!s.active || s.epoch != capture_epoch) return 0;
    return !s.started && !s.armed && !s.arm_epoch && s.attempted && !s.gpu ? 0 : -1;
}

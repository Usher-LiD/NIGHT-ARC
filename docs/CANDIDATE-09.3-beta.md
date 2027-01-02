# NIGHT ARC · Candidate-09.3-beta

**Full-Stack Live Telemetry Scopes & `0 ms` Dynamic Tone Curve Inspector (Public Beta)**

> `Candidate-09.3-beta` builds on `Candidate-09.2-beta` (TV-LED Dolby Vision RPU `97³` GPU / VPP mapping + 3-slot 3D-LUT calibration) and introduces a **zero-latency, demand-gated live optical & signal telemetry scope system** across both the LAN Web Console and 4K TV OSD.

---

## Live Hardware Previews / 实机运行实图

### 1. LAN Web Console — Always-On 3-Card Telemetry Scope Deck (`当前状态`)
![Web Console Live Telemetry Scopes](images/09.3-beta/web-status-scopes.png)

### 2. LAN Web Console — `0 ms` Dynamic Tone Curve & Highlight Roll-Off Inspector (`画面处理`)
![Web Console Dynamic Tone Curve Inspector](images/09.3-beta/web-picture-curve.png)

### 3. 4K TV OSD — Expanded Status Telemetry Deck (`状态栏展开`)
![4K TV OSD Status Scopes](images/09.3-beta/osd-status-scopes.png)

### 4. 4K TV OSD — Cinema Mini HUD (`观影迷你浮窗`, 576×192)
![4K TV OSD Cinema Mini HUD](images/09.3-beta/osd-mini-hud.png)

---

## Key Highlights / 核心特性

1. **Zero Video Latency (`0.00 ms`) & Zero Idle Overhead (`0.00%`)**:
   - Lease-based on-demand gating (`/run/night-arc/scope.lease`, `2.6 s` TTL): zero pixel copy and zero CPU/GPU overhead when no browser or TV OSD scope is viewing.
   - GPU sessions (`TV-LED` / `LLDV` 12-bit & `HDR10` / `HDR10+` 10-bit AMLY) copy only 16 active rows (`~180 KB`, `< 35 µs`) at `4 Hz` inside legal DMA-BUF ownership and offload all unpacking, `IPT-PQ-C2 → LMS → BT.2020`, Parade, and `CIE 1976 u'v'` math to a Cortex-A53 background worker (`{0,1,2,3}`).
   - `wire12` Cinema Mini HUD shrinks the composite scissor by `87.8%` to lower-left `576×192` (`1152×384` @ 4K) while preserving `81³` **FP32 Tetrahedral** interpolation (`gear = 1`).
2. **Kernel Dual-Source Hardware Telemetry (`/sys/class/amvecm/nac_vpp_hist`)**:
   - Exports live `VD1_HDR2` 128-bin luminance histograms + 65-point real hardware forward transfer curves (`hw_curve`) across VPP `HDR10`, `HDR10+` (latched authored ST 2094-40 Bezier gain), `HLG`, `LLDV`, and `TV-LED RPU`.
   - Automatically falls back to `VDIN0` hardware 64-bin gamma histograms (`hist_kind = 2`) for SDR native passthrough (with or without 3D-LUT) and HDR/DV native passthrough.
3. **Web Console Always-On Scopes & `0 ms` A/B Curve Preview**:
   - **Status Tab**: 3-card HiDPI `<canvas>` deck (Luminance Histogram + Active Tone Curve, 3-Channel RGB Parade / HDCP 15s Luminance Timeline, CIE 1976 `u'v'` Gamut Vector + 60-Frame GPU Budget / HPLL Genlock Line-Error Oscilloscope).
   - **Picture Tab**: Real-time `0 ms` client-side evaluator covering all **12 `libplacebo` curves + 3 Dolby RPU modes (`Dolby Reference / Hybrid Flagship / Custom Curve`) + `L2/L8` trims + `Gamma 0.80–1.20` + `VPP HDR10 Peak`**, Hard-Clip warning zone, `[Freeze Shot Histogram]`, and 4 optical KPI cards.
4. **4K TV OSD Two-Mode Scopes (`关闭 / 状态栏展开 / 观影迷你浮窗`)**:
   - Preserves the exact 3-tab menu layout (`当前状态 / 画面处理 / 系统设置`), adding one `实时光影示波器` selector at the bottom of `画面处理`.
   - In `观影迷你浮窗` mode: 1st `Back` collapses the main menu into the lower-left `576×192` Mini HUD; 2nd `Back` mutes it for the active session; auto-hides under `ALLM` gaming; clamps HDR TX OSD palette `<= 0x94` to prevent dark-room glare.
5. **Additional Polish Included**:
   - Portable non-root CI test stubs (`tests/stubs/`), updated bilingual `README` routing tables, and full 18-entry official CMv4.0 `L8` `target_display_index` lookup table.

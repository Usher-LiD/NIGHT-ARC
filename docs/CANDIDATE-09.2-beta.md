# NIGHT ARC · Candidate-09.2-beta

**Full-Chain TV-LED Dolby Vision RPU Tone Mapping (`97³` GPU / `VPP` Hardware) & Reliability Fixes (Public Beta)**

> `Candidate-09.2-beta` builds on `Candidate-09.0-beta` (3-slot gamut-matched dual-engine `.cube` 3D-LUT calibration) and introduces **end-to-end TV-LED Dolby Vision embedded RPU decoding and tone mapping** across both the Mali-G52 GPU engine (`97³` / `81³`) and the Amlogic T7 VPP `VD1_HDR2` 12-bit hardware engine, alongside key stability and hardware-driver fixes.

---

## 1. TV-LED Dolby Vision RPU Implementation / TV-LED 杜比视界 RPU 全链路实现

### End-to-End Architecture / 全链路架构
1. **3-Mode DV EDID Injection (`Off / TV-LED / LLDV`)**:
   - Replaces the legacy binary LLDV toggle with a three-way selector (`关闭 / TV-LED / LLDV`).
   - Selecting **`TV-LED`** synthesizes a standard Dolby Vision V2 VSVDB advertising the native embedded-RPU tunnel (`RGB 8-bit` standard tunnel and `10/12-bit 4:4:4` containers) so players output untouched Dolby Vision frames carrying frame-accurate RPU metadata instead of player-side LLDV tone mapping.
2. **Kernel Frame-Accurate RPU Extraction & CRC32 Verification (`nac_dvmeta.h`)**:
   - On every incoming `vdin0` frame, the kernel unpacks the embedded Dolby Vision RPU payload from the LSB bitplane of the top metadata rows and verifies its hardware CRC32.
   - Supports both **CMv2.9** and **CMv4.0** profiles, automatically detects the tunnel color space (`IPT-PQ-C2` vs `YCbCr`), and extracts **L1** dynamic shot luminance, **L2 / L8** colorist target-display trims, and **L5** active-area letterbox bars.
3. **Dual-Engine Mapping Pipeline**:
   - **Mali-G52 GPU Precision Engine (Unencrypted `≤30p` RGB / YUV444)**:
     - Automatically upgrades `≤25p` cinema playback to **`97³` `FP32` tetrahedral 3D LUT** (`97³ RPU 映射`), and runs **`81³` RPU mapping** (`81³ RPU 映射`) at `29.97/30p`.
     - Masks LSB parity bits on top RPU metadata rows to eliminate top-edge sparkle, honors `L5` active-area crops, and fuses seamlessly with the active 3D-LUT `.cube` calibration slot in a single `FP32` pass.
   - **Amlogic T7 VPP `VD1_HDR2` 12-Bit Hardware Engine (`50/60p`, HDCP 1.4/2.2, or Force VPP)**:
     - Builds shot-accurate `RPUL` double-buffered hardware curves (including `L2/L8` saturation/luminance trims) and commits them synchronously on shot cuts (`VPP RPU 映射`) without inter-frame smoothing lag.
4. **Non-Destructive Link Auto-Heal Watchdog**:
   - If an upstream AVR, splitter, or player erroneously subsamples a TV-LED tunnel to 4:2:2 and breaks RPU CRC checks, NIGHT ARC attempts one clean re-handshake and then falls back automatically to `LLDV` for the active session, restoring `TV-LED` once playback returns to idle.

---

## 2. Dolby RPU Mapping Modes / 杜比 RPU 映射模式详解

When playing TV-LED Dolby Vision (or when `TV-LED` EDID injection is enabled), both the TV OSD and Web Console expose **Dolby RPU Mode (`杜比 RPU 模式`)** and an independent **Colorist Trims (`调色师微调 L2/L8`)** toggle:

| Mode / 模式 | Mapping Behavior / 处理逻辑 | Recommended Use / 适用场景 |
|---|---|---|
| **Dolby Reference (`杜比基准`, Default)** | Strictly follows the source RPU's 3-anchor dynamic tone curve (`L1` min/mid/max) and colorist trims (`L2/L8`). The manual `Tone Curve` selector is automatically managed by Dolby Reference. | Reference cinema playback matching the Dolby mastering intent as closely as possible. |
| **Hybrid Flagship (`混合旗舰`)** | Combines RPU per-shot `L1` luminance anchors and `L2/L8` shadow/midtone colorist trims with your chosen `libplacebo` highlight roll-off curve (e.g., `Spline`, `BT.2390`). | Projectors and high-contrast rooms seeking Dolby shadow/midtone fidelity with customizable highlight roll-off. |
| **Custom Curve (`自选曲线`)** | Performs full TV-LED `IPT/YCbCr` tunnel decoding and `L1/L5` metadata handling while driving tone mapping entirely with your chosen `libplacebo` curve and screen calibration targets. | Users who prefer their own favorite `libplacebo` curve across all HDR and Dolby Vision titles. |
| **Colorist Trims (`调色师微调 L2/L8`: `On / Off`)** | Independently enables or disables per-shot colorist lift/gain/power and saturation trims authored for lower-luminance target displays. | Keep `On` for projector/reference viewing; toggle `Off` to compare untrimmed base curves. |

---

## 3. Additional Stability & Compatibility Fixes / 其余修复简要说明

- **Warm-Reboot Wi-Fi Auto-Recovery (`wifi_boot.py`)**: Automatically detects `mt7921s` SDIO wedge after warm reboots (zero scanned SSIDs) and recovers via soft-cycle + `wifi_dummy` / `mt7921s` hardware reset.
- **GPU → VPP Hot-Switch Flicker Fix**: Ensures `nac-ll422-present.py` never aborts mid-frame between `vdin0` external pool `CLAIM` and `RELEASE` on `SIGTERM`, preventing orphaned slots and VPP flicker loops.
- **TV-LED Input Gamut Telemetry**: Restores HDMI Input color gamut display (`BT.2020`) in GPU Precision mode and Web Console via live AVI InfoFrame parsing.
- **T7 `hdmirx` EMP & VSIF Hygiene**: Fixes `DMA_FROM_DEVICE` EMP buffer cache invalidation, `static bool emp_rcvd[4]` ISR state, `emp_type = -1` loop reset, and 6-VSYNC expiry for stale `HDR10+` / `DV` VSIF packets.
- **Misc. Safeguards & UI Polish**: Fixes mid-movie passthrough toggle peak-stats finalization, Blu-ray 1080p HDR/DV compatibility on non-4K displays, unified uppercase `TV-LED` / `DV（TV-LED）` / `DV（LLDV）` labels, and compound-term OSD line wrapping.

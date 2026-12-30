# NIGHT ARC

[简体中文](README.zh-CN.md) · [9.2-beta TV-LED RPU Notes](docs/CANDIDATE-09.2-beta.md) · [9.0-beta 3D-LUT Notes](docs/CANDIDATE-09.0-beta.md) · [Candidate-08.3 Release Notes](docs/CANDIDATE-08.3.md) · [Candidate-08.2 Release Notes](docs/CANDIDATE-08.2.md) · [Candidate-08 Architecture](docs/CANDIDATE-08.md) · [Development and licenses](docs/DEVELOPMENT.md) · [Report a problem](https://github.com/Usher-LiD/NIGHT-ARC/issues)

NIGHT ARC turns the HDMI input of a third-generation Amazon Fire TV Cube (gazelle) into a standalone home-theater HDMI video processor. Built for projector and home-cinema setups where the AVR already handles audio, it combines a precision **Mali-G52 GPU `81³` 3D LUT** dynamic tone-mapping engine with an **Amlogic T7 VPP `VD1_HDR2` 12-bit real-time hardware DTM engine + legitimate onboard HDCP 1.4 / 2.2 Repeater**, all driven by native `libplacebo v7.387.0` color science.

![A player feeds the AVR; video passes through the Cube to the display while the AVR handles audio. English and Chinese wiring diagram.](docs/wiring.png)

**Full USB Image Downloads (Stable & Public Beta):**
- **Latest Stable (`Candidate-08.3`):** With permission from the CoreELEC team, download **`NIGHT-ARC-Candidate-08.3-full.zip`** from the [Candidate-08.3 release page](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-08.3) (`NAC-20261225-Candidate-08.3.img`, [SHA-256](checksums/NAC-20261225-Candidate-08.3.img.sha256)).
- **TV-LED RPU + 3D-LUT Public Beta (`Candidate-09.2-beta` Pre-release):** Download **`NIGHT-ARC-Candidate-09.2-beta-full.zip`** (`NAC-20261230-Candidate-09.2-beta.img`, [SHA-256](checksums/NAC-20261230-Candidate-09.2-beta.img.sha256)) and optional `NAC-LUT-Test-Cubes.zip` from the [Candidate-09.2-beta pre-release page](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-09.2-beta). All full images include the matching `/flash/dovi.ko` module pre-installed—flash directly to a spare USB drive with [Rufus](https://rufus.ie/).

> **HDCP 1.4 / 2.2 Repeater Support (Candidate-08):** NIGHT ARC now enables the Amlogic T7's hardware HDCP 1.4 / 2.2 Repeater topology. On boot, the onboard `/vendor/bin/tee_hdcp` OP-TEE client provisions the Cube Gen 3's own factory-burned eMMC RPMB keys (**zero keys are bundled in the firmware image or repository**). HDCP-encrypted upstream sources (Apple TV, commercial UHD Blu-ray players, Android TV streaming boxes) automatically route through the VPU secure domain via the **VPP `VD1_HDR2` 12-bit hardware DTM engine** and re-encrypt downstream via `hdmitx21`. Unencrypted upstream sources never enable downstream HDCP encryption.

## What's New in Candidate-09.2-beta (Full-Chain TV-LED Dolby Vision RPU & Stability Fixes)

- **Full-Chain TV-LED Dolby Vision Embedded RPU Tone Mapping (`97³` GPU / `VPP` Hardware):**
  - **3-Way DV EDID Override (`Off / TV-LED / LLDV`):** Synthesizes standard Dolby Vision V2 VSVDB for embedded-RPU tunnels (`RGB 8-bit` & `10/12-bit 4:4:4`) with automatic link self-healing fallback to `LLDV` if an upstream device corrupts the tunnel via 4:2:2 subsampling.
  - **Kernel RPU Unpack & Dual-Engine Execution:** Extracts and CRC32-verifies **CMv2.9 / CMv4.0** RPU (`L1` dynamic luminance, `L2/L8` colorist trims, `L5` active-area crops, `IPT-PQ-C2` / `YCbCr` space) per frame. Unencrypted `≤25p` cinema upgrades automatically to **`97³` `FP32` tetrahedral RPU mapping** (`81³` at `29.97/30p`), while `50/60p`, HDCP-encrypted sources, or Force VPP run synchronous shot-cut **`VPP RPU` hardware mapping**.
  - **3 Dolby RPU Modes + Independent `L2/L8` Trims Toggle:** Choose between **Dolby Reference (`杜比基准`)**, **Hybrid Flagship (`混合旗舰`)**, and **Custom Curve (`自选曲线`)** in OSD and Web Console.
- **Additional Fixes:** Warm-reboot `mt7921s` SDIO Wi-Fi auto-recovery, GPU → VPP hot-switch flicker fix, TV-LED HDMI Input gamut telemetry, T7 `hdmirx` EMP cache & 6-VSYNC VSIF expiry fixes, and UI label/wrapping polish. Full details in [docs/CANDIDATE-09.2-beta.md](docs/CANDIDATE-09.2-beta.md).

## What's New in Candidate-09.0-beta (3-Slot Gamut-Matched Dual-Engine `.cube` 3D-LUT Calibration Beta)

- **Per-Display 3-Slot Gamut-Matched 3D-LUT Memory (`BT.709` / `DCI-P3` / `BT.2020`) + Live A/B Master Toggle:**
  - **SDR Native Passthrough (`0`-Frame Latency, HDCP-Compatible):** Automatically routes `BT.709` / `BT.601` SDR menus and films through the **`BT.709` `.cube`** via Kernel VPP `Direct 17³` hardware LUT (`0x39d0`), and `SDR2020` passthrough through **`BT.2020`**.
  - **GPU `81³` & VPP `SDR` Tone-Mapped Output:** Cascades `libplacebo` dynamic tone/gamut mapping with the active target gamut's `.cube` slot (**`BT.709`**, **`DCI-P3`**, or **`BT.2020`**)—single-pass `FP32` tetrahedral volume fusion on GPU `81³`, and `149-pt 1D OETF + 17³ color-residual` decoupled hardware LUT on VPP—hot-swapping `.cube` profiles on the exact frame `Mapped Output Gamut` changes.
  - **Safe Empty-Slot Auto-Bypass & `0 ms` VSYNC HDR/DV Passthrough Gate:** Empty slots bypass cleanly without cross-gamut misapplication; all HDR / Dolby Vision native passthrough and VPP `HDR10 Peak` are 100% hardware-bypassed on frame 0 with async workqueue SRAM loading.
- **TV OSD 2nd-Level Submenu & Bilingual Web Console:** Import standard `17³–65³` 3D `.cube` files per slot from any USB drive's root `NAC-LUT/` folder, `/storage/NAC-LUT/`, or direct browser upload, with per-slot Gamma target (`Auto / BT.1886 / Gamma 2.2 / Gamma 2.4`). Full details in [docs/CANDIDATE-09.0-beta.md](docs/CANDIDATE-09.0-beta.md).

## What's New in Candidate-08.3 (VPP HDR10-Peak OSD Fix & GPU `81³` Hysteresis Recovery)

- **Fixed Green OSD Menu Tint under VPP `HDR10 (Peak-Limited)` Output:** Removed the inverted `OSD1_HDR2_CTRL` (`0x38a0` bit 13 `mtx_on`) write in kernel `nac_vpp_tmo.c`, preserving `amcsc_pip.c`'s `HDR_BYPASS` (`bit 13 = 0`) and `MATRIXI` `+512` chroma offset so the OSD renders with accurate colors.
- **Refined GPU `81³` Dual-Gear Frame-Budget Guard (Rebuild-Aware Anti-False-Trigger & Auto-Recovery):** Discounts the `5.0 ms` transient `81³` 3D LUT rebuild cost during scene cuts and luminance fades, tightens overload detection to `6` consecutive steady frames above `period - 1.5 ms` (preventing false fallbacks during normal cinema playback), and adds dead-band hysteresis auto-recovery (`budget - 9.7 ms` for `48` steady frames / `~2 s`) so heavy full-frame `16:9` IMAX film-grain shots automatically upgrade back to full `FP32` tetrahedral interpolation once normal scenes resume. Full details in [docs/CANDIDATE-08.3.md](docs/CANDIDATE-08.3.md).

## What's New in Candidate-08.2 (12-Bit GPU Precision Upgrade & Per-Display Auto-Mapping)

- **Silicon-Verified GPU `81³` 12-Bit Precision Upgrade (Mali-G52):**
  - **`FP32` Tetrahedral 3D LUT Interpolation (`4× texelFetch` + `sampleVolume`):** Bypasses Mali-G52's `FP16`-rounded hardware trilinear sampler, recovering **100% of 12-bit bright-half gray codes** (up from `49.8%`), eliminating neutral-gray R/G/B crosstalk (`6.00 → 0.000 LSB`), reducing saturated skin/color error by **43.4%**, and running ~1.3 ms faster at `4K24` (`25.66 ms` vs `26.99 ms`).
  - **Dual-Gear Frame-Budget Guard:** Automatically runs `FP32` tetrahedral at `4K 23.976/24/25p` and `1080p/2K ≤30p`, dropping seamlessly to fast trilinear at `4K 29.97/30p`, while the 4K OSD is open, or if GPU frame timing approaches budget.
  - **4× Higher `libplacebo` Internal Tone-Curve Resolution (`lut_size = 1024`) + `GL_RGBA32F` Live Volume Upload**, paired with **cosited horizontal `4:2:2 → 4:4:4` chroma linear interpolation** across both 10-bit `HDR10/10+` and 12-bit `LLDV` GPU paths and a strict 4-channel `reuse_equal` guard eliminating high-contrast chroma fringing and gradient bleed.
- **Per-Display "Default Mode" (`Native Passthrough` / `Auto Tone Mapping`):**
  - Saved independently per connected display EDID in both TV OSD and Web Console (e.g., default to `Auto Tone Mapping` on a projector while keeping `Native Passthrough` on a TV).
  - Automatically enters GPU `81³` or VPP tone mapping from frame 0 for eligible `HDR10 / HDR10+ / LLDV / HLG / HDR Vivid` movies (including `50/60p` and HDCP streaming/UHD BD) with single-modeset dual-rate TX color locking, while keeping all SDR (`8/10/12-bit`, `RGB/YUV`) and `TV-LED` Dolby Vision strictly 1:1 passthrough. Manual mid-movie switches back to `Native Passthrough` latch cleanly for the active session and reset automatically on returning to an SDR menu.
- **Includes all Candidate-08.1 universal compatibility updates:** `25p LLDV` streaming fix & `25→50Hz` cadence fallback, `HDR Vivid (CUVA)` & `1080i` hardware deinterlacing, 4-level progressive fallback for legacy/VESA/DVI/micro-projectors, same-timing `RGB ↔ YUV` `vdin0` rearm, 1:1 passthrough bit-depth tracking, and per-display EDID override memory. Full details in [docs/CANDIDATE-08.2.md](docs/CANDIDATE-08.2.md).

## What's New in Candidate-08 (Major Dual-Engine Architecture Update)

- **Dual-Engine Semi-Automatic Hybrid DTM (`VPP Low-Latency Mode`):**
  - **Mali-G52 GPU `81³` Engine (default in `Auto`):** Keeps the exact frame-by-frame `libplacebo` scene statistics + `81³` 3D LUT + `AFBC 32×8` pipeline for unencrypted `≤ 30 fps` `YUV422` `HDR10`, `HDR10+`, and `12-bit LLDV (wire12)` cinema playback.
  - **Amlogic T7 VPP `VD1_HDR2` 12-Bit Hardware Engine (`0%` GPU load, `~8–15 ms` latency):** Automatically handles **`4K50/59.94/60` & `2K/1080p50/60` high-frame-rate HDR**, **HDCP 1.4 / 2.2 encrypted sources (`24p–60p`)**, **`HLG`**, and **`RGB / YUV444 / YUV420` progressive HDR**. Configurable globally across **Auto (`81³` Priority)**, **Auto (+ ALLM Game Mode)**, and **Force On (All HDR/LLDV via VPP)**.
- **100% Native `libplacebo v7.387.0` VPP LUT Generation & 4 VPP-Exclusive Controls:** Pure-CPU `nac_vpp_build_blob()` generates `48,224`-byte double-buffered `VPP8` LUT blobs (`OGAIN` PQ/HLG 2D grids with projector `exposure_k` anti-clipping, 12-bit `OETF`, 65-pt `CGAIN`, and `3×3` Pre-Blend linear gamut matrices). When VPP is active, OSD and Web Console dynamically reveal **VPP Output Range** (`SDR` / `HDR10 Peak`), **Highlight Color** (`Vivid` / `Natural` / `Film`), **Adaptation Speed** (`Normal` / `Calm` / `Fast` with `42%` L1 single-frame scene-cut reset), and **Genlock** (GPLv2 `HPLL_CTRL1` fractional PI servo).
- **Silicon-Verified Hitless Live SDR Gamut Reduction (`Auto` / `BT.709` / `DCI-P3` / `BT.2020`):** Fixes live gamut-switching corruption in both VPP (`VD1_HDR2` `gmt_bit_mode=1` `256=1.0`, exact D65 row-sum=256, `MATRIXO`/`CGAIN_COEF` sync) and GPU `81³` (`OSD1_HDR` `MATRIXI_EN_CTRL` atomic VSYNC guard + per-frame carrier re-assertion).
- **Full 16-Row Uncompressed OSD & Two-Line Hints:** Expands OSD to `1632×528` (`3264×1056` at 4K) with zero scrollbar, zero horizontal font compression, and natural two-line wrapping for engine mode hints.
- **Projector Power-Off / Standby HPD Pulse & DRM Primary Plane Self-Healing:** Guarantees DRM primary plane `alpha = 65535` and stale overlay cleanup after every modeset (preventing invisible/frozen OSD after HPD drops), tolerates offline KMS `EINVAL` cleanly during teardown, and seamlessly preserves active `81³` and `VPP` mapping across both short HPD pulses (e.g., Sony standby wake-up) and multi-hour `HPD=0` power-offs (e.g., Epson), while clearing mapping cleanly on SDR menus.
- **Includes all Candidate-03 → Candidate-07 foundations:** `1080p / 2K (2560×1440) / 4K` display support, adaptive passthrough format negotiation, `AV Sync (CEC+EDID)` with `15 ms` VPP / `175 ms` GPU static latency synthesis, and fast mode switches. Full details in [docs/CANDIDATE-08.md](docs/CANDIDATE-08.md).

## Signal Routing (`Candidate-08`)

| Signal arriving at HDMI IN | Active Engine & Path (`Auto` mode) |
|---|---|
| SDR menus and SDR films | Native passthrough with automatic RGB / YUV and bit-depth negotiation matched to the downstream display (mapping strictly off). |
| Unencrypted `24–30 fps` `YUV422` HDR10 / HDR10+ (`4K`, `2K`, `1080p`) | Native passthrough or **GPU `81³`** frame-by-frame DTM to SDR (`BT.2020`, `DCI-P3`, or `BT.709`, `10-bit` or dithered `8-bit`). HDR10+ supports both source-authored and manual `libplacebo` curves. |
| Unencrypted `24–30 fps` LLDV 4:2:2 12-bit (`4K`, `2K`, `1080p`) | Native `dv_vdin` 12-bit passthrough or **GPU `81³`** frame-by-frame mapped SDR (`12-bit` carrier at native resolution, or `10-bit` / dithered `8-bit` compatible output). |
| **HDCP 1.4 / 2.2 encrypted** HDR10 / HDR10+ / HLG / LLDV (`24–60 fps`) | Native passthrough (with HDCP repeater) or **VPP `VD1_HDR2` 12-bit** real-time hardware DTM (`~8–15 ms`, re-encrypted downstream). |
| **High-frame-rate (`50/59.94/60p`)**, **`HLG`**, **`RGB / YUV444 / YUV420`** HDR, or **ALLM** | Native passthrough or **VPP `VD1_HDR2` 12-bit** real-time hardware DTM (`4K50/60` outputs `YUV 4:2:2 12-bit`; `4K24` LLDV outputs `YUV 4:2:2 12-bit`, HDR10 outputs `YUV 4:4:4 10-bit`). |
| TV-led Dolby Vision | Native RGB 8-bit Dolby Vision tunnel passthrough (preserves DV signalling & HDCP repeater; mapping locked off). |

![Routing by received HDMI signal. Native and 4K24 mapping paths with bilingual labels.](docs/routes.png)

## Recommended First Run

1. Use a third-generation Fire TV Cube (`gazelle`) prepared for USB boot. Check firmware eligibility and USB boot instructions in the [original XDA guide](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/) and [CoreELEC hardware thread](https://discourse.coreelec.org/t/firetv-3rd-gen-cube-soc-t7-pop1-g-a311d2-variant/59617).
2. Download `NIGHT-ARC-Candidate-08.3-full.zip` from [GitHub Releases](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-08.3), verify `NAC-20261225-Candidate-08.3.img` against [checksums/NAC-20261225-Candidate-08.3.img.sha256](checksums/NAC-20261225-Candidate-08.3.img.sha256), and write it to a spare USB drive with [Rufus](https://rufus.ie/) (writing erases the target USB drive).
3. Connect **Player HDMI OUT → AVR → Cube HDMI IN**, and **Cube HDMI OUT → Projector or TV**. Open the IPv4 address shown on the OSD in a browser on your LAN (HTTP port 80, no passcode).
4. Play an HDR10, HDR10+, HLG, or LLDV movie, open **Picture Processing**, and enable **Dynamic Tone Mapping**. Set your screen's measured peak luminance, black level, and target SDR gamut (`Follow Display`, `BT.709`, `DCI-P3`, or `BT.2020`). Leave **VPP Low-Latency Mode** on **Auto (`81³` Priority)** unless you want all HDR/LLDV forced onto the low-latency VPP hardware engine.
5. Keep manual EDID injection off initially unless your player needs explicit LLDV / HDR10 / HDR10+ capability overrides.

## Feedback & Contributions

Reports from both unencrypted players (CoreELEC, Zidoo, HTPC) and HDCP 1.4/2.2 sources (Apple TV, UHD Blu-ray players, Android TV streaming boxes) across Epson/Sony/JVC/DLP projectors—especially native `1080p`, `2K (2560×1440)`, and legacy `BT.709` displays—are very welcome. When reporting an issue, mark the incident in the web console, export the diagnostic ZIP (reviewing network/device identifiers before posting publicly), and open a [GitHub Issue](https://github.com/Usher-LiD/NIGHT-ARC/issues) or email [dingli90@hotmail.com](mailto:dingli90@hotmail.com).

Maintainer: Usher-LiD · dingli90@hotmail.com

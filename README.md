# NIGHT ARC

[简体中文](README.zh-CN.md) · [Candidate-07 Release Notes](docs/CANDIDATE-07.md) · [Development and licenses](docs/DEVELOPMENT.md) · [Report a problem](https://github.com/Usher-LiD/NIGHT-ARC/issues)

NIGHT ARC turns the HDMI input of a third-generation Amazon Fire TV Cube (gazelle) into a standalone home-theater HDMI video processor. Built for projector and home-cinema setups where the AVR already handles audio, it lets you pass the original signal straight through or apply frame-by-frame `libplacebo` dynamic HDR-to-SDR tone mapping, switch target colour gamuts live on the same shot, and inspect the real HDMI output format in the on-screen display or LAN web console.

![A player feeds the AVR; video passes through the Cube to the display while the AVR handles audio. English and Chinese wiring diagram.](docs/wiring.png)

**Full USB Image Download (Candidate-07).** With permission from the CoreELEC team, download **`NIGHT-ARC-Candidate-07-full.zip`** directly from the [Candidate-07 release page](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-07), extract `NAC-20261217-Candidate-07.img` ([SHA-256](checksums/NAC-20261217-Candidate-07.img.sha256)), and flash it to a spare USB drive with [Rufus](https://rufus.ie/). The verified `/flash/dovi.ko` module is pre-installed in this full image.

> **Important Limitation — HDCP Not Supported:** NIGHT ARC's HDMI IN does **not** support HDCP-encrypted HDMI signals. Upstream devices, streaming apps, or operating systems that enforce mandatory HDCP output (such as Apple TV, commercial streaming sticks, Android TV OS enforcing HDCP 1.4/2.2, or encrypted commercial Blu-ray discs) **cannot be used** with NIGHT ARC and will stay black or blink periodically during HDCP re-authentication. Use unencrypted HDMI sources only (such as CoreELEC, HTPCs, or local media players outputting non-HDCP HDMI).

## What's New: Candidate-03 → Candidate-07

- **Ready-to-flash full USB image ZIP:** Direct Rufus `.img` archive with `/flash/dovi.ko` included (display EDID test fixtures serial-sanitized).
- **Adaptive native passthrough & 4K50/60 fixes:** Negotiates output colour space (`RGB / YUV444 / YUV422 / YUV420`) and bit depth (`8/10/12-bit`) against sink EDID, `dc_cap`, and TMDS bandwidth; fixes `4K50/60 YUV420` half-width timing detection on T7; adds **Blu-ray 1080p HDR Compatibility** and `nac_phy_diag` HDMI RX diagnostics.
- **1080p, 2K (`2560×1440`) & 4K display support:** Caps upstream synthesized EDID resolutions to the downstream display ceiling (avoiding double scaling), adds `2560×1440p24/25/30/50/60` kernel HDMI TX modes, dynamic-size VDIN capture pools (75% less CMA RAM at 1080p), and hardware DRM `plane 44` scaling when needed.
- **4-mode live SDR gamut reduction:** Hitless mid-movie switching between **Follow Display (`Auto`)**, **BT.709**, **DCI-P3** (native D65 P3 container), and **Force BT.2020**, plus ordered dithering for 8-bit displays.
- **Dual-channel `AV Sync (CEC+EDID)`:** Combines live CEC Dynamic Auto Lip-Sync (DALS) with static upstream EDID `Video_Latency` injection for non-CEC AVRs, dual-HDMI splitters, and optical/coax audio chains, with a live recommended player delay readout.
- **Faster mode switches & console responsiveness (Candidate-07):** `1.0s` waiting-UI grace window eliminates false desktop modesets during film transitions; single atomic DRM modeset + background vblank audit in LLDV removes `~1.08s` synchronous blocking; fine-grained web console locks keep `/api/state` under `75 ms` during Bluetooth scans; LLDV / HDR10 / HDR10+ fast re-handshakes preserve active frame-by-frame mapping instead of greying out or dropping to passthrough. Full details in [docs/CANDIDATE-07.md](docs/CANDIDATE-07.md).

## Signal Routing (`Candidate-07`)

| Signal arriving at HDMI IN | Available path |
|---|---|
| SDR menus and SDR films | Native passthrough with automatic RGB / YUV and bit-depth negotiation matched to the downstream display. |
| 24–30 fps HDR10 (`4K`, `2K 2560×1440`, `1080p`), including player DV→HDR10 | Native passthrough or frame-by-frame `81³` dynamic tone mapping to SDR (`BT.2020`, `DCI-P3`, or `BT.709`, `10-bit` or dithered `8-bit`). |
| HDR10+ with live HDMI dynamic metadata | Frame-by-frame mapping using the source-authored dynamic curve or a manual `libplacebo` curve (stored independently from regular HDR10). |
| Player-led Dolby Vision, LLDV 4:2:2 12-bit (`4K`, `2K`, `1080p` @ 24–30 fps) | Native passthrough or frame-by-frame mapped SDR (`12-bit` carrier at native resolution, or `10-bit` / dithered `8-bit` compatible output). |
| TV-led Dolby Vision | Native RGB 8-bit Dolby Vision tunnel with single-modeset entry and clean attribute restoration on exit. |
| High-frame-rate video (`> 30 fps`, including `4K50/59.94/60`) | Native passthrough path (includes `4K50/60 YUV420` horizontal pixel reconstruction). |

![Routing by received HDMI signal. Native and 4K24 mapping paths with bilingual labels.](docs/routes.png)

## Recommended First Run

1. Use a third-generation Fire TV Cube (`gazelle`) prepared for USB boot. Check firmware eligibility and USB boot instructions in the [original XDA guide](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/) and [CoreELEC hardware thread](https://discourse.coreelec.org/t/firetv-3rd-gen-cube-soc-t7-pop1-g-a311d2-variant/59617).
2. Download `NIGHT-ARC-Candidate-07-full.zip` from [GitHub Releases](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-07), verify `NAC-20261217-Candidate-07.img` against [checksums/NAC-20261217-Candidate-07.img.sha256](checksums/NAC-20261217-Candidate-07.img.sha256), and write it to a spare USB drive with [Rufus](https://rufus.ie/) (writing erases the target USB drive).
3. Connect **Player HDMI OUT → AVR → Cube HDMI IN**, and **Cube HDMI OUT → Projector or TV**. Open the IPv4 address shown on the OSD in a browser on your LAN (HTTP port 80, no passcode).
4. Play a 24p HDR10, HDR10+, or LLDV movie, open **Picture Processing**, and enable **Frame-by-Frame Mapping**. Set your screen's measured peak luminance, black level, and target SDR gamut (`Follow Display`, `BT.709`, `DCI-P3`, or `BT.2020`).
5. Keep manual EDID injection off initially unless your player needs explicit LLDV / HDR10 / HDR10+ capability overrides.

## Feedback & Contributions

Reports from non-HDCP local media players (CoreELEC boxes, Zidoo, HTPCs, unencrypted test/home sources) and Epson/Sony/JVC/DLP projectors—especially native `1080p`, `2K (2560×1440)`, and legacy `BT.709` displays—are very welcome. When reporting an issue, mark the incident in the web console, export the diagnostic ZIP (reviewing network/device identifiers before posting publicly), and open a [GitHub Issue](https://github.com/Usher-LiD/NIGHT-ARC/issues) or email [dingli90@hotmail.com](mailto:dingli90@hotmail.com).

Maintainer: Usher-LiD · dingli90@hotmail.com

# Candidate-07 · Release Notes & Audit (Candidate-03 → Candidate-07)

[English](../README.md) · [简体中文](../README.zh-CN.md) · [Development and licenses](DEVELOPMENT.md)

---

## 简体中文：从 Candidate-03 到 Candidate-07 的主要更新

> 注：`Candidate-04` 与 `Candidate-05` 为早期老设备兼容分支实验，未直接合入主线；`Candidate-06` 与 `Candidate-07` 在 `Candidate-03` 稳定基线上重新设计并完成了实机闭环验证。经 CoreELEC 团队同意，本版直接提供开箱即刷的完整 USB 镜像压缩包（启动分区已内置匹配版本的 `/flash/dovi.ko`）。

1. **原生直通格式自适应与 4K50/60 链路增强**
   - 按末端显示设备 EDID、`dc_cap` 与最大 TMDS 带宽自动协商直通输出色彩空间（RGB / YUV444 / YUV422 / YUV420）与色深（8 / 10 / 12-bit），解决此前部分 RGB / YUV 信号源与末端格式错配无画面问题。
   - 修复外置播放器 `4K50/60 YUV420` 模式下 Amlogic T7 水平采样折半（`<= 2048`）导致的分辨率识别与模式匹配问题。
   - 新增 **碟机 1080p HDR 兼容** 开关，并在内核 `hdmirx0` 暴露 `nac_phy_diag`（8 槽失锁边缘现场快照）与 `nac_phy_bw4_eq` 均衡调试接口。

2. **非 4K 显示设备支持（1080p / 2K QHD `2560×1440`）**
   - 上游合成 EDID 自动按末端显示设备真实支持的最高分辨率封顶（过滤超限 4K VIC / DTD / HDMI Forum 块），让上游蓝光机与播放器直接输出末端原生分辨率，避免双重缩放。
   - Linux 5.15.196 内核新增 `2560×1440p24/25/30/50/60` HDMI TX 时序支持，VDIN 采集池改为按输入分辨率动态分配（`1920×1080` 下 CMA 占用较 4K 降低 75%），并修复 Mali-G52 `1080p` `AFBC 32×8` 16 行垂直宏块对齐与 `vdin_afbce` 线性池门禁；必要时支持 DRM `plane 44` 硬件无损缩放输出。

3. **四档 SDR 映射色域缩限（观影中零中断热切换）**
   - 新增四档输出色域策略：**跟随显示设备**、**BT.709**、**DCI-P3**（满量程原生 D65 P3 直出）、**强制 BT.2020**。
   - 全程调用 `libplacebo v7.387.0` 原生色域映射管线（保持 `81³` 3D LUT 架构），8-bit 输出末端自动启用有序抖动消除色带；观影途中切换色域无需重启采集会话。

4. **音画同步增强：`音画同步（CEC+EDID）`**
   - 在原有 CEC 动态音频延迟广播（DALS）基础上，同步向上游合成 EDID 的 `0x000C03` VSDB 注入静态 `Video_Latency`（直通态与动态映射态分档报告），兼容无 CEC 功放、前端双 HDMI 音画分离及光纤/同轴直出场景；OSD 与网页实时展示**建议前端音频延迟**。
   - 修复复合多 VSDB EDID 延迟块漏读问题，并将单轮 CEC 消息排空能力提升至 64 帧、异常自动重开 `/dev/aocec`。

5. **切模黑屏收敛、并发解耦与重握手稳定性加固（Candidate-07）**
   - **减少切模黑屏与冗余重握手**：`wait_for_input()` 增加 `1.0s` 待机 UI 宽限窗口与 `100 ms` 快速锁定确认，消除常规 `< 1s` 进退片消隐期内虚假拉起 `--waiting` 桌面导致的双重重握手；LLDV `player/display.so` 将画面层、CRTC 模式与 `FRAC_RATE_POLICY` 合并为**单次原子 DRM modeset**，`fractional_timing` 支持幂等跳过并将 22-vblank 测频移入可中断后台线程（省去 `~1.08s` 同步阻塞）；TV-LED 入口消除二次色彩属性预提交。
   - **Web 控制台细粒度锁解耦**：拆分为 `EDID_LOCK`、`BT_LOCK`、`STATE_LOCK`、`USAGE_LOCK`；实测在 8 秒蓝牙扫描或 EDID 写入持锁期间，`/api/state`（`< 75 ms`）与 `/api/usage`（`< 10 ms`）零阻塞响应并返回 `"busy"` 状态；诊断 ZIP 改为 `256 KiB` 流式分块压缩（峰值内存 `< 2 MiB`）。
   - **重握手恢复与映射状态保持**：修复 LLDV / HDR10 / HDR10+ 观影途中调整 `音画同步（CEC+EDID）`、EDID 注入或执行 `HDMI 重新握手`（播放机 `< 2s` 快速重锁）后“逐帧映射”按钮置灰锁死或掉回直通的问题，重握手完成后自动恢复原开启的逐帧映射状态。

---

## English: Summary of Changes (Candidate-03 → Candidate-07)

> Note: `Candidate-04` and `Candidate-05` were experimental legacy-sink branches left unmerged. `Candidate-06` and `Candidate-07` implement the clean unified architecture directly on the verified `Candidate-03` baseline. With permission from the CoreELEC team, `Candidate-07` is distributed as a complete ready-to-flash Rufus USB `.img` archive (with `/flash/dovi.ko` pre-installed).

1. **Adaptive Native Passthrough & High-Frame-Rate Diagnostics**
   - Negotiates passthrough HDMI output color space (`RGB`, `YUV444`, `YUV422`, `YUV420`) and bit depth (`8/10/12-bit`) against sink EDID, `dc_cap`, and TMDS clock budget.
   - Fixes `4K50/60 YUV420` horizontal half-pixel reporting (`<= 2048`) on Amlogic T7, adds a **Blu-ray 1080p HDR Compatibility** toggle, and exposes `nac_phy_diag` (8-slot unlock ring snapshot) and `nac_phy_bw4_eq` in `hdmirx0`.

2. **Non-4K Display Support (`1080p` & `2K QHD 2560×1440`)**
   - Caps upstream synthesized EDID resolutions to the downstream display's native ceiling to prevent double scaling.
   - Adds `2560×1440p24/25/30/50/60` HDMI TX timings and dynamic-geometry VDIN capture pools in Linux `5.15.196` (75% lower CMA footprint at `1080p`), 16-row Mali-G52 `AFBC 32×8` macro-tile alignment for `1080p`, and hardware DRM `plane 44` scaling when required.

3. **4-Mode SDR Gamut Reduction (Live Hitless Switching)**
   - Adds **Follow Display (`Auto`)**, **BT.709**, **DCI-P3** (native full-container D65 P3), and **Force BT.2020** modes powered by native `libplacebo v7.387.0` gamut mapping (`81³` LUT) plus ordered dithering for 8-bit sinks.

4. **Dual-Channel Lip-Sync: `AV Sync (CEC+EDID)`**
   - Combines live CEC Dynamic Auto Lip-Sync (DALS) reporting with static `Video_Latency` injection into the upstream `0x000C03` HDMI VSDB for non-CEC AVRs, dual-HDMI audio/video splitters, and S/PDIF outputs, plus a live **Recommended Player Audio Delay** readout in OSD and Web Console.
   - Fixes multi-VSDB EDID latency parsing, expands CEC burst draining to 64 frames, and auto-reopens `/dev/aocec` on I/O faults.

5. **Mode-Switch Latency Reduction, Fine-Grained Console Locks & Re-Handshake Resilience (Candidate-07)**
   - Adds a `1.0s` grace window before spawning `overlay.py --waiting` (eliminating false desktop modesets during `< 1s` film transitions), merges LLDV `player/display.so` panel setup + `FRAC_RATE_POLICY` into a **single atomic DRM modeset** with idempotent `fractional_timing` skip and interruptible background vblank auditing (removing the `~1.08s` synchronous block), and removes redundant TV-LED pre-modesets.
   - Splits the LAN console's global mutex into `EDID_LOCK`, `BT_LOCK`, `STATE_LOCK`, and `USAGE_LOCK` (`< 75 ms` `/api/state` polling even during 8-second Bluetooth discovery) and streams diagnostic ZIP exports in `256 KiB` chunks.
   - Fixes LLDV, HDR10, and HDR10+ mid-playback fast re-handshakes (`< 2s` HPD pulse when toggling `AV Sync (CEC+EDID)`, EDID overrides, or `HDMI Re-handshake`) so frame-by-frame mapping never greys out and automatically resumes when previously active.

---

## Release Checksums / 发行校验值

| File / 组件 | Bytes / 字节 | SHA-256 |
|---|---:|---|
| `NIGHT-ARC-Candidate-07-full.zip` (ready-to-flash archive) | 371,377,304 | `fd6a022492752c133cbd36af8220f48ece8e6dd55ca67e00266893591106fcdb` |
| `NAC-20261217-Candidate-07.img` (sanitized public full USB image, includes `/flash/dovi.ko`) | 1,619,001,344 | `f3202713a8ca4152a587b59a3b182764efbf775ec68f5dbcb50e919b438b36f8` |
| `/flash/KERNEL.IMG` | 24,438,784 | `6547f00ef992d49e2d8430052fdbbbbceb915babe970c0fd97d4734161f86cfa` |
| `/flash/dovi.ko` | 471,896 | `f6c26659a255447685ceac9441e399c999b1fae9c6435c48d70e14a14dd7f8f7` |
| `/flash/dtb.img` | 88,064 | `14b5cbe0a113d2254d9afb8b738a47777727a59af8003cc1e4afa89050bbd6ba` |
| `/flash/SYSTEM` | 219,090,944 | `8e0c6da27f03245b505088cfb698f9fb972f00b5004bcd2d91ba4e15350c1bbe` |
| `libplacebo.so.387` | 1,028,768 | `fd1c47e6cf77595d14b02eaf0e2716e78b37b476ec29bd9a5e2d32b434ec8fc7` |
| `night-arc-map.so` | 75,984 | `7064dc5dffe0de391bdda5800c094ab711193a16714a9441fc928c3018a5afb4` |
| `native` | 3,320,792 | `a0e12559b9bb3ffe67b9e915c1c5fbed274f91b59aa1ba9f55d4ce03dcb71bb1` |
| `native-capture-trial` | 3,321,496 | `dfcb7f7c30393827b90f9d4643b15fb69dd20d86801c09e9af52416e0edf0e3c` |
| `player/native-ll422-candidate` | 3,321,616 | `021fe4f3c635ea877ccf7f667c61806b5139d71ba6db73e63260a2da492c17cb` |
| `player/display.so` | 71,792 | `3554ab25f28db7e1c5961792ca00f685349ec85e35523f9bd02951ea1585f7b5` |
| `settings-display.so` | 71,240 | `84d0ffb36bb54f39a8a94f95e27e9f4b33aab38c05981bd0eb8dab0c1c3fd64c` |

Full binary component digests are tracked in [component-hashes.tsv](component-hashes.tsv). Base CoreELEC / Linux / libplacebo / GCC corresponding source archives remain available under the [Candidate-03 release assets](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-03-windows-builder), while all `Candidate-03 → Candidate-07` kernel patches, C controllers, GPU mappers, and runtime sources are included directly in this Git tag.

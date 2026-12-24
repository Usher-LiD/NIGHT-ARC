# Candidate-08.2 · Release Notes & Technical Audit (GPU `81³` 12-Bit Precision Upgrade & Per-Display Auto-Mapping)

[English](../README.md) · [简体中文](../README.zh-CN.md) · [Candidate-08 Architecture](CANDIDATE-08.md) · [Development and licenses](DEVELOPMENT.md)

---

## 简体中文：Candidate-08.2 升级内容详解

`Candidate-08.2` 在 `Candidate-08 / 08.1` 双擎混合架构基线上，针对 **Mali-G52 GPU `81³` 影院精算引擎的 12-bit 数学采样精度** 完成了真机实测驱动的底层升级，并新增了全链路无闪屏联动的 **「默认处理模式（原生直通 / 自动映射，按显示设备独立记忆）」**。

### 1. GPU `81³` 影院引擎 12-bit 全链路精度升级（Mali-G52 硬件实测验证）

- **`FP32` 四面体 3D LUT 插值（`4× texelFetch` + `sampleVolume`）**：
  - 硬件探针在 Amlogic T7 Mali-G52（`/dev/dri/renderD128`）上实测证实：`GL_RGBA16F` 纹理在调用硬件 `GL_LINEAR` 三线性采样时，纹理滤波单元会将插值权重与结果全部截断至 IEEE `FP16`，导致亮部 `[0.5, 1.0]` 区间丢失 **50.2%** 的 12-bit 灰阶码值（`731 / 1468`），并在中性灰阶上引入高达 **`6.00 LSB`（12-bit）** 的跨通道偏色串扰。
  - `Candidate-08.2` 在着色器中实现了基于 4 次未滤波 `texelFetch` 的纯 `FP32` 四面体插值（`sampleVolume`）：**100% 恢复亮部全部 12-bit 连续灰阶码值**，灰阶最大误差从 `6.17 LSB` 降至 `1.12 LSB`（均值 `0.387 LSB`），**中性灰阶 R/G/B 跨通道串扰归零（`0.000 LSB`）**，高饱和肤色与色彩过渡误差降低 **43.4%**；且因仅读取 4 个未滤波纹素（对比硬件三线性的 8 个纹素），在 900 MHz Mali-G52 上运行 `4K24 wire12` 反而比硬件三线性更快（**`25.66 ms` vs `26.99 ms`**）。
- **智能双档帧预算保护**：
  - `4K 23.976 / 24 / 25p` 及 `1080p / 2K ≤ 30p` 自动启用满精度 `FP32` 四面体档；
  - `4K 29.97 / 30p`、4K 观影呼出透明 OSD 面板期间、或连续 4 个非 OSD 帧 GPU 耗时逼近帧预算（`1000/fps - 2.5 ms`）时，自动无感切回快速硬件三线性档，确保零掉帧。
- **`libplacebo` 内部色调曲线采样密度 4 倍升级（`lut_size = 256 → 1024`）+ `GL_RGBA32F` 实时 3D LUT 上传**：
  - 将 `night-arc-map.so` 与 `player/chain.so` 中 `pl_color_map_params.lut_size` 提升至 `1024`，并将 `729×729` `81³` 实时体积上传纹理升级为 `GL_RGBA32F`，消除暗部近黑与高光滚降拐点的分段折线感。
- **双路径 `4:2:2 → 4:4:4` 共址水平色度插值 + `LLDV wire12` 严密 4 通道快速复用护卫**：
  - 在 `10-bit HDR10 / HDR10+`（`AMLY422` 解包计算着色器 + 11-bit 半步精度保留）与 `12-bit LLDV`（`PAIR_READ_COSITED`）两条 GPU 管线统一实现奇像素 `0.5*(CbCr[i] + CbCr[i+1])` 共址线性插值；
  - 将 `nac_ll422_carrier.py` 的相邻像素复用条件收紧为 `codes.y != codes.w || codes.xz != nextCodes.xz` 全 4 通道相等判定，彻底消除红/蓝高对比字幕边缘锯齿及微弱色度渐变上的相邻像素串色。

### 2. 新增「默认处理模式」（`原生直通` / `自动映射`，按末端显示设备 EDID 独立记忆）

- **按显示设备独立记忆**：在 TV OSD「画面处理」与局域网控制台「映射」面板新增 **`默认处理模式`（`Default Mode`）**，持久化于 `/storage/.config/night-arc/screens/<edid_sha256>/default_mapping`（未设置默认均为 `原生直通`）。例如接投影仪时设为 `自动映射`，换接到电视时自动保持 `原生直通`，互不干扰。
- **三路引擎全格式无闪屏入片联动**：
  - 开启 `自动映射` 后，非加密 `≤ 30p` GPU `81³` `HDR10 / HDR10+`（`run_film`）、非加密 `≤ 30p` GPU `81³` `LLDV`（`run_ll422`）以及所有 VPP 可映射格式（`4K 50/60p`、HDCP 1.4/2.2 加密流媒体/碟机、`HLG`、`HDR Vivid`、微投 `25→50Hz` 倍频回退、`ALLM` / 强制 VPP）在入片第 0 帧自动激活映射；
  - C 控制器与 `vpp-policy.env` 同步预计算 **`≤ 30Hz`（`MAPPED_TX_LO_*`）** 与 **`50/60Hz`（`MAPPED_TX_HI_*`）** 高低帧率双档映射色度与位深，并补齐 T7 `/dev/vdin0` 交接窗口（`hw_info` `0x11` 锁定位）实时快照读取，从 `4K60 SDR` 桌面切入 `4K24` 或 `4K60` 电影均一次握手直接锁定目标格式，零二次闪屏；
  - **SDR 与 TV-LED 严格保护**：所有 SDR（`8 / 10 / 12-bit`、`RGB / YUV444 / 422 / 420`，含播放器桌面菜单与 SDR 影片）及杜比视界 `TV-LED` 隧道 100% 保持原生直通，退回菜单瞬间自动复位，零花菜单。
- **观影中手动切直通防打架闩锁**：默认设为 `自动映射` 时，若观影中途手动点击 `原生直通` 对比画面，系统自动建立本场会话防打架闩锁（跨功放/投影短时重握手也不会被后台强行拉回映射）；退出回 SDR 菜单、信号断开 `≥ 8 秒` 或手动点回 `逐帧映射` 时自动解锁，下一部影片继续自动进入映射。

---

## English: Candidate-08.2 Summary of Changes

1. **Silicon-Verified GPU `81³` 12-Bit Precision Upgrade (Mali-G52)**
   - **`FP32` Tetrahedral 3D LUT Interpolation (`4× texelFetch` + `sampleVolume`):** Bypasses Mali-G52's `FP16` hardware trilinear rounding, recovering **100% of 12-bit bright-half gray codes** (up from `49.8%`), eliminating neutral-gray R/G/B crosstalk (`6.00 → 0.000 LSB`), cutting saturated skin/color error by **43.4%**, and running ~1.3 ms faster at `4K24` (`25.66 ms` vs `26.99 ms`).
   - **Dual-Gear Frame-Budget Guard:** Engages `FP32` tetrahedral at `4K 23.976/24/25p` and `1080p/2K ≤ 30p`, dropping seamlessly to fast hardware trilinear at `4K 29.97/30p`, while the 4K OSD overlay is open, or if measured GPU frame times approach budget.
   - **4× Internal Tone-Curve Density (`lut_size = 1024`) + `GL_RGBA32F` Live Volume Upload**, paired with **cosited horizontal `4:2:2 → 4:4:4` chroma linear interpolation** across both 10-bit `HDR10/10+` and 12-bit `LLDV` GPU paths and a strict 4-channel `reuse_equal` guard.
2. **Per-Display "Default Mode" (`Native Passthrough` / `Auto Tone Mapping`)**
   - Stored independently per connected display EDID in TV OSD and Web Console.
   - Automatically engages GPU `81³` or VPP tone mapping from frame 0 for all eligible `HDR10 / HDR10+ / LLDV / HLG / HDR Vivid` movies (including `50/60p` and HDCP streaming/UHD BD) with dual-rate pre-negotiated TX color locking and `/dev/vdin0` handoff snapshot continuity, while keeping all SDR (`8/10/12-bit`, `RGB/YUV`) and `TV-LED` Dolby Vision strictly 1:1 passthrough.
   - Respects manual mid-movie switches back to `Native Passthrough` for the remainder of the viewing session and resets automatically upon returning to an SDR menu or after `≥ 8 s` signal loss.

---

## Release Checksums / 发行校验值

| File / 组件 | Bytes / 字节 | SHA-256 |
|---|---:|---|
| `NIGHT-ARC-Candidate-08.2-full.zip` (GitHub Release archive) | 371,460,738 | `0f663eaf0cf06f6730f6fc8462cc7ef56da5eb831d2b3b74fdb2c23e70512061` |
| `NAC-20261224-Candidate-08.2.img` (full USB image, includes `/flash/dovi.ko`) | 1,619,001,344 | `6e242b39882dfcf136496b8e7ca7a62d7f18119146218b22dca82cf8aa41e8b2` |
| `/flash/KERNEL.IMG` | 24,449,024 | `4ccd60e8d34389991e97b5e7c34f00a07c22fd2ac14f247bcd66d6fcbe16975f` |
| `/flash/dovi.ko` | 471,896 | `f6c26659a255447685ceac9441e399c999b1fae9c6435c48d70e14a14dd7f8f7` |
| `/flash/dtb.img` | 98,912 | `0bd54c4f81f433cd47cd916d6c76ef052af53da2d8bf38dc5ac6dd9be77cf4a9` |
| `/flash/SYSTEM` | 219,090,944 | `8e0c6da27f03245b505088cfb698f9fb972f00b5004bcd2d91ba4e15350c1bbe` |
| `libplacebo.so.387` | 1,028,768 | `fd1c47e6cf77595d14b02eaf0e2716e78b37b476ec29bd9a5e2d32b434ec8fc7` |
| `night-arc-map.so` | 75,136 | `b5a2d474ab3ebeb0f447c4fabf74460e6137047f51abda4b6b113d9e295f3abf` |
| `player/chain.so` | 75,544 | `076026bd2301d44529bb42c45437284e5595c9c3bba60914044ce35740cb8629` |
| `native` | 3,321,056 | `5d6f33c5e138c66f912e2a442ecbeae48024ef260bd2a0674d6977ca7348bd00` |
| `native-capture-trial` | 3,387,648 | `5d2c4d31caba3cae61c845351d6373921c1d241a1350a1c6c4dfc15d1bbcfc11` |
| `player/native-ll422-candidate` | 3,388,344 | `6631f75a4fb2e725386cd174f271a75c57fee5a83f459ce95f52edc602c9d2ea` |
| `player/display.so` | 71,864 | `b0632fb006723c383d3760ad92c0f627717ab4ef63d5c9ae2969ef8f9d266f08` |
| `settings-display.so` | 71,296 | `ce55362bdaa975fa637c659b2ac481db1c52f7a9dacc0ded6c31b51499e6663e` |

Full binary component digests are tracked in [component-hashes.tsv](component-hashes.tsv).

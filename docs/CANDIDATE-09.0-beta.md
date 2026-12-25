# Candidate-09.0-beta · Release Notes & Technical Audit (3-Slot Gamut-Matched Dual-Engine `.cube` 3D-LUT Calibration Beta)

[English](../README.md) · [简体中文](../README.zh-CN.md) · [Candidate-08.3 Notes](CANDIDATE-08.3.md) · [Candidate-08.2 Notes](CANDIDATE-08.2.md) · [Candidate-08 Architecture](CANDIDATE-08.md) · [Development and licenses](DEVELOPMENT.md)

---

## 简体中文：Candidate-09.0-beta 校色公测版技术详解

`Candidate-09.0-beta` 在 `Candidate-08.3` 稳定基线之上，引入了面向家庭影院投影仪与显示设备的 **三色域自动匹配 · 双引擎全链路 `.cube` 3D-LUT 校色系统**。本版本作为 `9.0` 系列首个公开测试版（GitHub `Pre-release`），默认不预载任何人工偏色表，开箱即标准无偏色画面。

### 1. 三色域槽位架构（`BT.709` / `DCI-P3` / `BT.2020`）与「映射输出色域」协同机制

每台末端显示设备（按 EDID SHA-256 独立记忆于 `/storage/.config/night-arc/screens/<edid_sha256>/lut3d_{bt709,dci_p3,bt2020}.cube`）拥有三个独立的色域校色槽位及一个全局实时 A/B 对比总开关：

- **SDR 原生直通（0 帧延迟，兼容 HDCP 1.4/2.2 加密流媒体）**：
  - 普通 SDR 桌面菜单与 SDR 电影（`BT.709` / `BT.601`，自动识别 `Limited` 与 `Full` 范围及下游 `RGB / YUV` 传输格式）自动命中 **`BT.709` 槽位**，通过内核 VPP `POST2_MTX (0x39a0) → VPP_LUT3D (0x39d0, 17³) → POST_MTX (0x32b0)` 12-bit 硬件夹心管线直通输出（代数对偶矩阵往返误差 `≤ 1 LSB / 4095`，主路由保持「原生直通」）；
  - `SDR BT.2020`（`HDRTYPE_SDR2020`）原生直通自动命中 **`BT.2020` 槽位**。
- **GPU `81³` 精算与 VPP `SDR` 动态映射（先后接力，一次成型）**：
  - 第一棒由 `libplacebo` 完成 HDR→SDR 动态色调映射与感知色域缩限（按「映射输出色域」将片源 `BT.2020` 母带平滑收敛至 `BT.2020`、`DCI-P3` 或 `BT.709`）；
  - 第二棒自动认准当前实际生效的输出色域，调用对应的 **`BT.709`**、**`DCI-P3`** 或 **`BT.2020`** 校色表（观影中途切换「映射输出色域」同帧无感热切对应 `.cube`）：
    - **Mali-G52 GPU `81³` 影院引擎**：通过 `pl_frame target.lut`（`PL_LUT_NATIVE`）在单遍 `FP32` 体积构建中一步融合动态色调曲线、色域缩限与任意 `17³ ~ 65³` `.cube` 校色表，经 `81³ FP32` 四面体插值输出，零二次量化损耗，且 OSD 菜单在 `volumeLut` 之后独立合成，保持菜单文本清晰可读；
    - **Amlogic T7 VPP `VD1_HDR2` 硬件引擎**：采用 **`149 点 1D OETF` 主曲线 + `17³ VPP_LUT3D` 纯三维色彩残差解耦架构**（含近黑 `Y_lin < 0.002` 斜率正则化护卫与 SRAM `R/B` 轴转置写入），消除 `17³` 粗网格直接承载非线性 Gamma 时的高光过曝与暗部底噪放大。
- **空槽位安全旁路 & HDR/杜比视界直通 `0 ms` VSYNC 硬门控**：
  - 无需填满全部三个槽位：当前信号命中的色域槽位若未导入 `.cube`，硬件自动无损旁路，绝不拿其他色域表错套；
  - 所有 HDR / 杜比视界原生直通（`HDR10 / HDR10+ / HLG / HDR Vivid / LLDV / TV-LED DV`，含 `vf->dv_input`、`vf->vsif.size` 与 `nac_hdmitx21_is_hdr_or_dv()` 三重杜比隧道检测）及 VPP `HDR10（限峰）` 在内核 VSYNC 第 0 帧 100% 硬件旁路，并通过异步工作队列（`nac_lut3d_sram_work`）在进程上下文装表，杜绝切台与进出 LLDV 时出现错色闪帧。

### 2. `.cube` 规范校验、前台 TV OSD 二级菜单与双语网页控制台

- **严格 `.cube` 安全校验与 Gamma 基准识别**：支持标准 `17³ ~ 65³` 纯 3D `.cube`（兼容 UTF-8 BOM），自动拦截含 `LUT_1D_SIZE` 的复合表、1D 表或非 `[0, 1]` 域表；支持从注释头/文件名自动识别 `BT.1886` / `Gamma 2.2` / `Gamma 2.4` 基准，亦可在每个槽位单独手动指定。
- **多途径导入**：自动扫描任意外接 U 盘根目录 `NAC-LUT/` 文件夹及本机 `/storage/NAC-LUT/`；TV OSD「画面处理 → `3D-LUT 校色表`」提供紧凑二级子菜单（不增加一级列表滚动），局域网中英双语网页控制台支持三槽位标签页、U 盘一键导入与浏览器本地 `.cube` 直传。

---

## English: Candidate-09.0-beta Summary of Changes

1. **Per-Display 3-Slot Gamut-Matched 3D-LUT Architecture (`BT.709` / `DCI-P3` / `BT.2020`)**
   - **SDR Native Passthrough (`0`-Frame Latency, HDCP-Compatible):** Automatically routes `BT.709` / `BT.601` SDR menus and films (`Limited` & `Full` range, `RGB` & `YUV`) through the **`BT.709` `.cube`** via Kernel VPP `POST2_MTX → VPP_LUT3D (17³) → POST_MTX` (`≤ 1 LSB` 12-bit dual sandwich roundtrip), and `SDR2020` passthrough through **`BT.2020`**.
   - **GPU `81³` & VPP `SDR` Dynamic Tone-Mapped Output:** Cascades `libplacebo` dynamic tone/gamut mapping with the active target gamut's `.cube` slot (**`BT.709`**, **`DCI-P3`**, or **`BT.2020`**)—single-pass `FP32` tetrahedral volume fusion on GPU `81³` (keeping OSD UI text un-warped), and `149-pt 1D OETF + 17³ color-residual` decoupled hardware LUT on VPP—hot-swapping slots on the exact frame `Mapped Output Gamut` changes.
   - **Safe Empty-Slot Auto-Bypass & `0 ms` VSYNC HDR/DV Passthrough Hard Gate:** Empty slots bypass cleanly without cross-gamut misapplication; all HDR / Dolby Vision native passthrough (`HDR10 / 10+ / HLG / HDR Vivid / LLDV / TV-LED DV`) and VPP `HDR10 Peak` are 100% hardware-bypassed on frame 0 with async workqueue SRAM loading.
2. **Strict `.cube` Validation, TV OSD 2nd-Level Submenu & Bilingual Web Console**
   - Validates `17³–65³` pure 3D `.cube` files (rejecting `1D+3D` combo LUTs and non-unit domains), auto-detects or manually overrides per-slot Gamma targets (`BT.1886 / Gamma 2.2 / Gamma 2.4`), and supports importing from any USB drive's root `NAC-LUT/` directory, `/storage/NAC-LUT/`, or direct browser file upload.

---

## Release Checksums / 发行校验值

| File / 组件 | Bytes / 字节 | SHA-256 |
|---|---:|---|
| `NIGHT-ARC-Candidate-09.0-beta-full.zip` (GitHub Pre-release archive) | 371,497,435 | `675f7202b8e5af2ea341be183429fab7dc90ef12a6a7cbb0fef1a746adee930d` |
| `NAC-20261225-Candidate-09.0-beta.img` (full USB image, includes `/flash/dovi.ko`) | 1,619,001,344 | `4d13fc9acab0cdd8b765b903ea88c6f67da18a6099cb74049c2cc9a6e5f00557` |
| `NAC-LUT-Test-Cubes.zip` (optional 6 visual color-cast & 65³ identity test `.cube` pack) | 1,268,852 | `f051b0901ce11c30bf3db71ac1746738b6f943f85623a653c2df0a743a27c1fe` |
| `/flash/KERNEL.IMG` | 24,457,216 | `8fb34ded70093c330aecb9a9beab574642051d751d357df70b6f003a980877d7` |
| `/flash/dovi.ko` | 471,896 | `f6c26659a255447685ceac9441e399c999b1fae9c6435c48d70e14a14dd7f8f7` |
| `/flash/dtb.img` | 98,912 | `0bd54c4f81f433cd47cd916d6c76ef052af53da2d8bf38dc5ac6dd9be77cf4a9` |
| `/flash/SYSTEM` | 219,090,944 | `8e0c6da27f03245b505088cfb698f9fb972f00b5004bcd2d91ba4e15350c1bbe` |
| `libplacebo.so.387` | 1,028,768 | `fd1c47e6cf77595d14b02eaf0e2716e78b37b476ec29bd9a5e2d32b434ec8fc7` |
| `night-arc-map.so` | 77,432 | `2a4da69d78c9e54f55c43bc5973cba7cec164b86cb80dcf4fb7410bbc3768489` |
| `player/chain.so` | 77,768 | `dad0d56fe3ae336869c8aff125906611f1f5c7537393d4dc1f332357666814be` |
| `native` | 3,321,056 | `5d6f33c5e138c66f912e2a442ecbeae48024ef260bd2a0674d6977ca7348bd00` |
| `native-capture-trial` | 3,387,648 | `5d2c4d31caba3cae61c845351d6373921c1d241a1350a1c6c4dfc15d1bbcfc11` |
| `player/native-ll422-candidate` | 3,388,344 | `6631f75a4fb2e725386cd174f271a75c57fee5a83f459ce95f52edc602c9d2ea` |
| `player/display.so` | 71,864 | `b0632fb006723c383d3760ad92c0f627717ab4ef63d5c9ae2969ef8f9d266f08` |
| `settings-display.so` | 71,296 | `ce55362bdaa975fa637c659b2ac481db1c52f7a9dacc0ded6c31b51499e6663e` |

Full binary component digests are tracked in [component-hashes.tsv](component-hashes.tsv).

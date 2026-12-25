# Candidate-08.3 · Release Notes & Technical Audit (VPP HDR10-Peak OSD Fix & GPU `81³` Hysteresis Gear Recovery)

[English](../README.md) · [简体中文](../README.zh-CN.md) · [Candidate-08.2 Notes](CANDIDATE-08.2.md) · [Candidate-08 Architecture](CANDIDATE-08.md) · [Development and licenses](DEVELOPMENT.md)

---

## 简体中文：Candidate-08.3 修复与优化详解

`Candidate-08.3` 是基于 `Candidate-08.2` 的维护与调度精炼更新，修复了 VPP `HDR10（限峰）` 输出模式下 OSD 菜单偏绿的寄存器极性问题，并根据 Mali-G52 满频电影实测数据完善了 GPU `81³` 双档帧预算护卫的防误判与自动无感回升机制。

### 1. 修复 VPP「HDR10（限峰）」输出模式下 OSD 菜单呈绿色偏色的问题

- **根因定位（`src/ce/nac_vpp_tmo.c`）**：
  - 在 Amlogic T7 `amvecm`（`set_hdr2_v0.c`）硬件定义中，`OSD1_HDR2_CTRL`（`0x38a0`）的 **bit 13** 为 `hdr_mtx_param->mtx_on`（**`1 = 开启 HDR2 核心`，`0 = HDR_BYPASS 旁路`**）。
  - VPP 映射激活时，内核 `amcsc_pip.c` 原本已正确将 `OSD1_HDR` 配置为 `HDR_BYPASS`（`bit 13 = 0`、`MTX_ONLY = 1`，仅通过输入矩阵 `MATRIXI` 将 OSD 的 RGB 转换至 YCbCr 并叠加 `+512` 色度零点偏置，后端 `MATRIXO` 关闭）。
  - 此前 `nac_vpp_tmo.c` 在 `out_range == 1`（`HDR10 限峰`）分支中误将 bit 13 写为 `1`，强行打开了 HDR2 核心而 `MATRIXO` 仍处于关闭态，导致送入 VPP 混合器的 OSD 色度丢失 `+512` 偏置（`Cb≈0, Cr≈0`），解码呈现刺眼纯绿。
- **修复结果**：
  - 移除 `nac_vpp_tmo.c` 对 `OSD1_HDR2_CTRL` bit 13 的反向覆盖，保持 `amcsc_pip.c` 预设的 `HDR_BYPASS` 状态，并补充内核寄存器闭环回归断言，确保 VPP `SDR` 与 `HDR10（限峰）` 两种输出模式下 OSD 色彩与可读亮度均完全正常。

### 2. 优化 GPU `81³` 智能双档帧预算护卫（防切镜误降档 + 带死区自动无感回升）

- **切镜与明暗渐变 `81³` 算表开销扣除（防误伤）**：
  - Mali-G52 @ `900 MHz` 真机逐帧剖析表明：画面明暗渐变或镜头切换触发 `81³` 3D LUT 体积重建（`table_rebuilt=True`）时，单帧会叠加固定的 `~4.9 ms` 瞬态算表耗时（常规宽银幕 `2.39:1` 电影稳态仅 `~34.6 ms`，算表帧约 `39.5 ms`，仍在 `24p = 41.67 ms` 帧周期以内，并未掉帧）。
  - `foreground-reader.py` 现对 `table_rebuilt=True` 的重建帧自动扣除 **`5.0 ms`** 瞬态算表额度后再评估着色器稳态负载，并将超预算门限从连续 4 帧（`周期 - 2.5 ms`）收紧为**连续 6 帧稳态超过 `周期 - 1.5 ms`**（`24p` 为 `40.17 ms`、`25p` 为 `38.50 ms`），彻底消除常规宽银幕电影与明暗渐变的误判降档。
- **带防抖死区的滞回自动恢复（能降也能升，零乒乓切换）**：
  - 针对 `16:9` IMAX 满画幅重胶片颗粒（稳态 `~44.9 ms`）等真正超预算的重负载段落，保留自动降入硬件三线性档（降至 `~35.8 ms`）的零掉帧兜底能力，同时解决了 `08.2` 一旦触发降档即整部影片锁定不恢复的问题。
  - 新增 **`9.7 ms` 滞回安全死区**（大于实测四面体与三线性最大档位耗时差 `9.06 ms`）：重负载镜头过去后，只要稳态耗时连续 **48 帧（约 2 秒）**回落至 `预算 - 9.7 ms` 以内（`24p` 为 `≤ 30.47 ms`），即**自动无感升回满血 `FP32` 四面体插值档（`TETRA_FP32`）**；呼出 OSD 菜单期间自动暂停恢复计数，物理杜绝档位来回乒乓切换。

---

## English: Candidate-08.3 Summary of Changes

1. **Fixed Green OSD Menu Tint under VPP `HDR10 (Peak-Limited)` Output (`src/ce/nac_vpp_tmo.c`)**
   - On Amlogic T7 (`set_hdr2_v0.c`), `OSD1_HDR2_CTRL` (`0x38a0`) bit 13 is `hdr_mtx_param->mtx_on` (`1 = enable HDR2 core`, `0 = HDR_BYPASS`). `amcsc_pip.c` already places `OSD1_HDR` in `HDR_BYPASS` (`bit 13 = 0`, `MTX_ONLY = 1`) so `MATRIXI` converts OSD RGB to YCbCr with the `+512` neutral chroma offset while `MATRIXO` remains off.
   - Removed the inverted `bit 13 = 1` override under `out_range == 1` (`HDR10 Peak`), eliminating the `Cb≈0, Cr≈0` green OSD tint while keeping PQ-attenuated OSD luminance accurate.
2. **Refined GPU `81³` Dual-Gear Frame-Budget Guard (`src/runtime/foreground-reader.py`)**
   - **Rebuild-Aware Overload Detection:** Discounts the `5.0 ms` transient `81³` LUT rebuild cost (`table_rebuilt=True`) during scene cuts and luminance fades, and tightens fallback triggering to `6` consecutive steady frames above `period - 1.5 ms` (`40.17 ms` at `24p`, `38.50 ms` at `25p`), preventing false fallbacks during normal cinema playback.
   - **Dead-Band Hysteresis Auto-Recovery:** After backing off to hardware trilinear during heavy full-frame `16:9` IMAX film-grain shots, automatically upgrades back to full `FP32` tetrahedral interpolation once steady GPU frame timing stays within `budget - 9.7 ms` (`≤ 30.47 ms` at `24p`, wider than the measured `9.06 ms` gear delta to guarantee zero oscillation) for `48` consecutive frames (`~2 s`).

---

## Release Checksums / 发行校验值

| File / 组件 | Bytes / 字节 | SHA-256 |
|---|---:|---|
| `NIGHT-ARC-Candidate-08.3-full.zip` (GitHub Release archive) | 371,460,081 | `f27aa5d04bb5d8b998c16ae14866fa8e136e3dfc7c3c3f607ef9dc162559b849` |
| `NAC-20261225-Candidate-08.3.img` (full USB image, includes `/flash/dovi.ko`) | 1,619,001,344 | `1f0f47f100c2f3dfcf0f89f97664069b5f490d738b9cebf2a45d723274678e1a` |
| `/flash/KERNEL.IMG` | 24,451,072 | `645f9caeda5a8dbe49ab3a1d47224e7a2d283c49fa70962c8098378a77db6eff` |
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

# Candidate-08 · Release Notes & Architecture Audit (Dual-Engine GPU `81³` + VPP `VD1_HDR2` Hybrid DTM & T7 HDCP Repeater)

[English](../README.md) · [简体中文](../README.zh-CN.md) · [Candidate-07 Notes](CANDIDATE-07.md) · [Development and licenses](DEVELOPMENT.md)

---

## 简体中文：Candidate-08 核心升级（双擎混合动态映射 + 合规 T7 HDCP 1.4/2.2 中继）

> 注：`Candidate-08` 在已实机验收的 `Candidate-07` 基线上，将 **Mali-G52 GPU `81³` 逐帧精确映射引擎** 与 **Amlogic T7 VPP `VD1_HDR2` 12-bit 硬件实时动态色调映射引擎 + 板载合规 HDCP 1.4 / 2.2 Repeater 中继链路** 深度融合为统一的双擎半自动混合架构。全链路色彩学与色调映射曲线严格基于原生 `libplacebo v7.387.0` 运算生成，零闭源私有用户态依赖。

1. **双擎半自动混合动态映射架构（`VPP 低延迟模式` 三档全局策略）**
   - **Mali-G52 GPU `81³` 精算引擎（默认优先）**：非加密、`≤ 30 fps`、`YUV422`（`3840×2160`、`2560×1440`、`1920×1080`）下的 `HDR10`、`HDR10+` 与 `12-bit LLDV（wire12）` 100% 保持原 `libplacebo` 场景亮度统计 + `81³` 3D LUT + `AFBC 32×8` 送显基线。
   - **VPP `VD1_HDR2` 硬件实时引擎（自动兜底 / 手动强制）**：`0%` GPU 算力占用、`~8–15 ms` 超低直通级延迟，自动接管：
     - **高帧率 HDR**：`4K50 / 59.94 / 60Hz`、`2K50/60`、`1080p50/60` 动态色调映射；
     - **HDCP 1.4 / 2.2 加密片源**：`24p–60p` Apple TV、正版 4K UHD 蓝光碟机、流媒体盒子加密视频在 VPU 安全域内直接完成动态色调映射并由下游 `hdmitx21` 合规重加密输出；
     - **HLG 广电 / 直播 HDR** 与 **RGB / YUV444 / YUV420 逐行 HDR**；
     - **三档模式**：`自动（81³ 优先）`（默认）、`自动（含 ALLM 游戏联动）`（识别主机/PC ALLM 自动切入 `~8 ms` VPP 引擎）、`强制开启`（全格式 HDR/LLDV 走 VPP 引擎）。

2. **合规 Amlogic T7 HDCP 1.4 / 2.2 Repeater 中继与安全内存保护**
   - 设备树（`nac-candidate08.dtb`）启用 `amhdmitx { repeater_tx = <0x01>; }` 与 `hdmirx { repeat = <0x01>; rpt_only_mode = <0x00>; }`，并在 `hdmi_rx_repeater.c` 中保护 NAC 自定义合成 EDID 不被下游热插拔覆盖。
   - `start-development` 开机在 `tee-supplicant` 就绪后自动通过板载原厂 `/vendor/bin/tee_hdcp`（OP-TEE TA `1a658fe8-...`）从 Cube Gen 3 出厂 eMMC RPMB 安全区注入 `hdcp_tx22`、`hdcp_tx14`、`hdcp_rx14`、`hdcp_rx22` 四把硬件密钥（镜像与仓库零密钥文件捆绑），内核自动使能 `RX_HDCP2x_CTRL_PWD_IVCRX` 并对未加密上游严禁下游误开 HDCP 加密；修复功放级联下 HDCP 2.2 SKE `RPT_EARLY_AUTH`、`topo_updated`、`seq_num_M` 回绕重认证及功放切源后残留 `HDCP22 state=1`（已认证但未解密）误判；`vdin_canvas.c` 在进程上下文按需通过 OP-TEE 保护 HDCP VPP 采集缓冲，并在 `/sys/class/hdmirx/hdmirx0/nac_hdcp_diag` 暴露完整中继遥测。

3. **全格式 VPP 路由边界与 `libplacebo` 原生硬件色表生成（`VPP8` 双缓冲）**
   - `mapper.c` 新增纯 CPU `nac_vpp_build_blob()`，100% 调用 `libplacebo v7.387.0` 原生函数构建 `16×8×149` PQ 2D `OGAIN`、`8×4×149` HLG 2D `OGAIN`、`149` 点 12-bit `OETF`（`BT.1886 + Gamma` 或 `HDR10 限峰 PQ`）、`65` 点 `CGAIN` 与 `3×3` Pre-Blend 线性色域矩阵，并引入动态曝光增益因子 `K = max(1.0, 200.0 / peak_nits)` 彻底消除低亮度投影（`25–150 nits`）下的 `64x` 12-bit 硬件增益上限截断。
   - **SDR 与 TV-LED 杜比视界**：`映射开关` 严格锁定为 `原生直通`（保留杜比标准隧道与 HDCP 中继）。
   - **HDR10+**：同时支持 `HDR10+ 自带曲线`（内核 ST 2094-40 贝塞尔曲线对齐用户标定 `peak_nits`）与 `手选曲线`（`libplacebo` 曲线 + `VD1_HDR2` 128-bin 硬件直方图）。
   - **LLDV 4:2:2**：GPU 模式下保持 `12-bit wire12` 满精度链路；未开启映射时通过 `dv_vdin` 保持 `YUV 4:2:2 12-bit` 原生隧道直通；在 VPP 引擎执行 LLDV 映射（`nac_vpp_lldv_dtm_enabled()`）时，`vdin0` 以 `10-bit YUV422 BT.2020 PQ` 送入 `VD1_HDR2` **12-bit 内部运算管线**，无论 **`4K24` 还是 `4K50/60`** 均输出满精度 **`YUV 4:2:2 12-bit SDR BT.2020`**（若 `LLDV 映射输出位深` 手动选择 `10-bit 兼容` 则 `4K24` 输出 `YUV 4:4:4 10-bit`）。

4. **4 项 VPP 引擎专属动态菜单（非 VPP 模式下自动完全隐藏）**
   - **VPP 输出动态范围**：`SDR（投影标准）`（默认） / `HDR10 限峰（电视高亮）`（按标定峰值重构 PQ EOTF 与静态 `MaxCLL`/`MaxLum` 元数据，不支持 PQ 的投影自动置灰锁定 SDR，开启时 `OSD1_HDR` 保持旁路确保 OSD ~115 nit 舒适亮度）。
   - **高光色彩倾向**：`鲜艳保色` / `电影自然`（默认） / `胶片通透`（驱动 65 点 `VD1_CGAIN_LUT` 高光生理褪色滚降）。
   - **动态适应速度**：`标准` / `沉稳防闪烁` / `敏捷响应`（帧率归一化 IIR 滤波 + `≥ 42%` L1 直方图跳变单帧瞬时切镜重置）。
   - **帧率同步锁相 (Genlock)**：`开启`（默认） / `关闭`（GPLv2 纯整数 PI 伺服微调 T7 `HPLL_CTRL1` 17-bit 小数分频将收发相位锁定在 `≤ 3` 行，异构帧率下单窗口无扰动自动旁路）。

5. **双引擎实机验证的零花屏 `色域缩限` 实时切换**
   - **VPP 模式修复**：修正 `nac_vpp_tmo.c` 中 `VD1_HDR2_CTRL[7:6]=1`（`gmt_bit_mode=1`）与 `VD1_HDR2_GMUT_CTRL=0x18`（`256=1.0 | oo_33bit`）精确 D65 行和归一化，并随 `BT.2020 / BT.709 / DCI-P3` 及下游 `RGB / YUV` 输出格式（`nac_hdmitx21_is_rgb()` 精确对消 `VP_CMS_CSC0`）同步切换 `VD1_HDR2_MATRIXO` 与 `CGAIN_COEF` 矩阵，杜绝 32-bit 累加溢出花屏；`enable=0 -> 0` 时禁止误触 `policy_dirty`。
   - **非 VPP（GPU `81³`）模式修复**：`set_hdr2_v0.c` 仅在显式生命周期锁 `nac_vpp_ll422_carrier_active()` 且 `(READ_VPP_REG(0x2743) & 0x3) == 0` 的 `12-bit` 字节载体激活期间将 `OSD1_HDR2_MATRIXI_EN_CTRL`（`0x38db`）保持为 `0`，确保所有 `YUV444 / RGB`（`HDR10`、`DV-as-HDR10`、`HDR10+`、`1080p/2K`、`10-bit AB30`）模式下 `0x38db == 1` 零误伤；`backend.sync_vpp_hardware()` 在 GPU 影片会话期间跳过冗余 sysfs 写入；`nac-ll422-present.py` 加入零开销逐帧 mmap 载体护卫与切色域后 36 帧观察窗口。

6. **动态 HDMI TX 格式协商、同帧率 `SDR <-> LLDV` 双向隧道重建与全尺寸无滑块 OSD**
   - 彻底消除长驻 `v13d1_auto` 进程受开机 `NAC_TX_COLORSPACE/COLORDEPTH` 环境变量冻结的问题，改为随实时 RX 信号与 `/run/night-arc/vpp-policy.env` 动态协商：`4K24/50/60` LLDV 直通与 VPP 映射均输出 **`YUV 4:2:2 12-bit`**，`4K50/60` HDR10/HLG VPP 映射输出 **`YUV 4:2:2 12-bit`**（`594 MHz`），`4K24` HDR10/10+/HLG VPP 映射输出 **`YUV 4:4:4 10-bit`**。
   - 建立完整的同帧率 `SDR 桌面 <-> LLDV 正片` 双向 `vdin0` 重建状态机与内核 `vdin_stop_dec` `hdmi_dv_config(false)` 复位，兼容播放机 `Dolby Vision=1/2` + `1-YUV422` 及单帧 VSIF 抖动防抖，杜绝退片后菜单花屏与 OSD 跳变。
   - OSD 升级为 **`1632×528`（4K 下 `3264×1056`）全量 16 行直出无滑块布局**，移除横向字体压缩，并为 `VPP 低延迟模式` 等长说明提供中英文自然两行折行（零 `"…"` 截断）。

7. **投影开关机 / 长时待机 HPD 脉冲恢复与 DRM 主平面 `alpha=65535` 自愈**
   - **双层主平面透明度自愈**：在 C 控制器（`native`、`native-capture-trial`、`native-ll422-candidate`）、`settings-display.so` / `player/display.so` 及 `plane_layout.py` 中新增 `nac_restore_primary_plane_alpha()` / `restore_primary_plane_opacity()`，每次 `SETCRTC` 后自动将 DRM Primary Plane `alpha` 恢复为 `65535` 并清理残留 Overlay Plane，彻底根治 HPD 断连退出后 OSD 透明不可见（前台假死）问题。
   - **离线优雅退出与跨待机映射保持**：`display_owner.py`、`nac_ll422_transport.py`、`nac-sdr12-tx-path.py` 与 `nac-ll422-present.py` 在下游 HPD 脉冲 / `VIC: 0 invalid` 期间容忍 KMS 离线 `EINVAL`/`TimeoutError` 并以 `returncode=0` 优雅释放资源（不再误置 `skip_initial`）；`foreground.py` 修复 `run_native()` 在 `rc=78/79` 移交前误删保持标记的问题，支持索尼短脉冲与爱普生数小时 `HPD=0` 关机冻结倒计时，开机后自动恢复 `81³` / `VPP` 映射，同时确保退回 SDR 菜单时绝不误映射。

---

## English: Candidate-08 Summary of Changes

1. **Dual-Engine Hybrid Dynamic Tone Mapping (`VPP Low-Latency Mode`: `Auto`, `Auto + ALLM`, `Force On`)**
   - Preserves the **Mali-G52 GPU `81³` 3D LUT engine** as default for unencrypted `≤ 30 fps` `YUV422` `HDR10`, `HDR10+`, and `12-bit LLDV (wire12)` cinema playback.
   - Adds the **Amlogic T7 VPP `VD1_HDR2` 12-Bit Real-Time Hardware DTM engine** (`0%` GPU load, `~8–15 ms` latency) for `50/60p` high-frame-rate HDR, **HDCP 1.4/2.2 encrypted sources** (`24p–60p`), `HLG`, `RGB / YUV444 / YUV420` progressive HDR, and optional `ALLM` game console/PC auto-engagement.
2. **Legitimate T7 HDCP 1.4 / 2.2 Repeater Architecture**
   - Enables hardware repeater topology in `nac-candidate08.dtb` while preserving NAC's custom upstream EDID synthesis, provisions all four factory-burned eMMC RPMB keys (`TX 2.2/1.4` + `RX 2.2/1.4`) via onboard `/vendor/bin/tee_hdcp` OP-TEE on boot (zero keys bundled in firmware/repo) while keeping downstream TX strictly unencrypted whenever upstream RX is unencrypted, hardens AVR HDCP 2.2 SKE/topology/`seq_num_M` and post-input-switch `HDCP22 state=1` detection, and dynamically protects VDIN0 capture memory via OP-TEE during HDCP VPP sessions.
3. **100% Native `libplacebo v7.387.0` VPP LUT Generation, 4 VPP Controls & Hitless Gamut Reduction**
   - Pure-CPU `nac_vpp_build_blob()` generates `48,224`-byte double-buffered `VPP8` LUT blobs (`OGAIN` PQ/HLG 2D grids with projector `exposure_k` anti-clipping, 12-bit `OETF`, 65-pt `CGAIN`, and `3×3` Pre-Blend linear gamut matrices).
   - Dynamically reveals **VPP Output Range** (`SDR` / `HDR10 Peak`), **Highlight Color** (`Vivid` / `Natural` / `Film`), **Adaptation Speed** (`Normal` / `Calm` / `Fast` with `42%` L1 scene-cut reset), and **Genlock** (GPLv2 `HPLL_CTRL1` fractional PI servo) only when VPP is active.
   - Fixes live `sdr_gamut` switching corruption in both VPP (`VD1_HDR2` `gmt_bit_mode=1` `256=1.0`, exact D65 row-sum=256, `MATRIXO`/`CGAIN_COEF` sync) and GPU `81³` (`OSD1_HDR` `MATRIXI_EN_CTRL` atomic VSYNC guard + per-frame carrier re-assertion).
4. **Full 16-Row Uncompressed OSD, Two-Line Hints & Projector Standby HPD/Alpha Self-Healing**
   - Expands OSD to `1632×528` (`3264×1056` at 4K) with zero scrollbar, zero horizontal font compression, and natural two-line wrapping for mode hints.
   - Adds idempotent DRM primary plane `alpha = 65535` & stale overlay plane self-healing across C controllers, `settings-display.so` / `display.so`, and Python `plane_layout.py`; tolerates offline KMS `EINVAL` cleanly during HPD drops (`returncode=0`); and preserves active `81³` / `VPP` mapping across both short Sony HPD pulses and multi-hour Epson `HPD=0` power-offs without false carry-over onto SDR menus.

---

## Release Checksums / 发行校验值

| File / 组件 | Bytes / 字节 | SHA-256 |
|---|---:|---|
| `NIGHT-ARC-Candidate-08-full.zip` (GitHub Release archive) | 371,449,064 | `f78558e48ed94ab84f0a3cf979ec0baa85bc2ecb9f8768ae9ab23909f237b57d` |
| `NAC-20261220-Candidate-08.img` (full USB image, includes `/flash/dovi.ko`) | 1,619,001,344 | `51f49afc687264fe027360f4d900ea7354cde4a609d79a9c8d90d3f6f5e64673` |
| `/flash/KERNEL.IMG` | 24,451,072 | `67f59d6ead17a2eb8fb17df0b154ee09af66b5b953878815c992ad4f0d6010c7` |
| `/flash/dovi.ko` | 471,896 | `f6c26659a255447685ceac9441e399c999b1fae9c6435c48d70e14a14dd7f8f7` |
| `/flash/dtb.img` | 98,912 | `0bd54c4f81f433cd47cd916d6c76ef052af53da2d8bf38dc5ac6dd9be77cf4a9` |
| `/flash/SYSTEM` | 219,090,944 | `8e0c6da27f03245b505088cfb698f9fb972f00b5004bcd2d91ba4e15350c1bbe` |
| `libplacebo.so.387` | 1,028,768 | `fd1c47e6cf77595d14b02eaf0e2716e78b37b476ec29bd9a5e2d32b434ec8fc7` |
| `night-arc-map.so` | 76,600 | `4529df3039724012244f1bcb8ec78566a3f56d3198a1e0cf72b99ba7c379f2a3` |
| `player/chain.so` | 76,952 | `7e5720e1d84625fe7fd47d1a5fc2724db4b66e74df813d8289142aadc19c9dbe` |
| `native` | 3,321,056 | `5d6f33c5e138c66f912e2a442ecbeae48024ef260bd2a0674d6977ca7348bd00` |
| `native-capture-trial` | 3,387,576 | `5ed68c9a5b73b34c093550c8a575c7b0643afcc687c98668290c31fb07672683` |
| `player/native-ll422-candidate` | 3,387,952 | `8f7bbbddd97840514946cbca5dbd7cfb815ffe1d65dc436cc0d23689c8174d41` |
| `player/display.so` | 71,864 | `b0632fb006723c383d3760ad92c0f627717ab4ef63d5c9ae2969ef8f9d266f08` |
| `settings-display.so` | 71,296 | `ce55362bdaa975fa637c659b2ac481db1c52f7a9dacc0ded6c31b51499e6663e` |

Full binary component digests are tracked in [component-hashes.tsv](component-hashes.tsv).

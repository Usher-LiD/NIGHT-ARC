# NIGHT ARC

[English](README.md) · [9.2-beta TV-LED RPU 说明](docs/CANDIDATE-09.2-beta.md) · [9.0-beta 校色公测说明](docs/CANDIDATE-09.0-beta.md) · [Candidate-08.3 更新说明](docs/CANDIDATE-08.3.md) · [Candidate-08.2 更新说明](docs/CANDIDATE-08.2.md) · [Candidate-08 架构说明](docs/CANDIDATE-08.md) · [开发环境与许可证](docs/DEVELOPMENT.md) · [反馈问题](https://github.com/Usher-LiD/NIGHT-ARC/issues)

NIGHT ARC 将第三代 Amazon Fire TV Cube（gazelle）的 HDMI 输入改造为独立家庭影院 HDMI 视频处理器，面向“功放负责音频、Cube 负责视频”的投影与电视系统。从 `Candidate-08` 起采用**双引擎半自动混合架构**：将 **Mali-G52 GPU `81³` 逐帧精算引擎** 与 **Amlogic T7 VPP `VD1_HDR2` 12-bit 硬件实时动态映射引擎 + 板载合规 HDCP 1.4 / 2.2 Repeater 中继** 深度融合，全链路色调映射与色域转换严格基于原生 `libplacebo v7.387.0`。

![推荐接线：播放器到功放，功放到 Cube HDMI IN，Cube HDMI OUT 到显示设备。图中附英文。](docs/wiring.png)

**完整刷机镜像下载（双通道）**
- **稳定版推荐（Candidate-08.3 Latest）**：经 CoreELEC 团队同意，在 [Candidate-08.3 发行页](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-08.3) 提供完整稳定版刷机包 **`NIGHT-ARC-Candidate-08.3-full.zip`**，解压得到 `NAC-20261225-Candidate-08.3.img`（[SHA-256 校验值](checksums/NAC-20261225-Candidate-08.3.img.sha256)）。
- **TV-LED RPU + 3D-LUT 公测版（Candidate-09.2-beta Pre-release）**：在 [Candidate-09.2-beta 发行页](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-09.2-beta) 提供新增 **TV-LED 杜比视界内嵌 RPU 全链路动态映射** 与 **三色域 3D-LUT 校色** 的最新公测刷机包 **`NIGHT-ARC-Candidate-09.2-beta-full.zip`**（`NAC-20261230-Candidate-09.2-beta.img`，[SHA-256 校验值](checksums/NAC-20261230-Candidate-09.2-beta.img.sha256)）及可选测试表包 `NAC-LUT-Test-Cubes.zip`。所有镜像启动分区均已内置匹配版本的 `/flash/dovi.ko`，使用 [Rufus](https://rufus.ie/zh/) 直接写入备用 U 盘即可启动。

> **合规 HDCP 1.4 / 2.2 Repeater 中继支持（Candidate-08 重大新增）**：NIGHT ARC 现已启用 Amlogic T7 硬件 HDCP 1.4 / 2.2 Repeater 拓扑。开机时自动通过板载原厂 `/vendor/bin/tee_hdcp`（OP-TEE）从 Cube Gen 3 出厂 eMMC RPMB 安全区注入本机四把硬件密钥（**镜像与代码仓库零密钥文件捆绑**）。接入 Apple TV、正版 4K UHD 蓝光碟机、原生 Android TV 流媒体盒子等 HDCP 加密片源时，系统自动切入 VPU 安全域下的 **VPP `VD1_HDR2` 12-bit 硬件实时动态映射引擎** 并经下游 `hdmitx21` 合规重加密输出；未加密上游严禁下游误开 HDCP 加密。

## Candidate-09.2-beta 公测版新增要点（TV-LED 杜比视界 RPU 全链路映射 & 稳定性修复）

- **TV-LED 杜比视界内嵌 RPU 全链路解析与双引擎动态映射**：
  - **三档 DV EDID 注入（`关闭 / TV-LED / LLDV`）与链路自愈**：`TV-LED` 档注入标准 Dolby Vision V2 VSVDB（支持 RGB 8-bit 标准隧道及 10/12-bit 4:4:4 容器），若上游链路误做 4:2:2 降采样导致 RPU CRC 连续损坏，自动重握手并在本会话无损自愈降级至 `LLDV`。
  - **内核实时 RPU 解包 + 双擎协同**：逐帧解析并 CRC32 校验 **CMv2.9 / CMv4.0** RPU（`L1` 动态亮度、`L2/L8` 调色师微调、`L5` 黑边裁切、`IPT-PQ-C2 / YCbCr` 空间）。非加密 `≤25p` 影院自动升级 **`97³` `FP32` 四面体 RPU 映射**（`29.97/30p` 走 `81³ RPU 映射`），`50/60p`、HDCP 加密或强制 VPP 走镜头级即时同步的 **`VPP RPU 映射`**。
  - **三种杜比 RPU 模式 + 独立 `调色师微调（L2/L8）` 开关**：支持 **`杜比基准`**（忠实遵循 RPU 3 锚点与调色师微调）、**`混合旗舰`**（融合 RPU 暗部/中灰锚点与自选高光滚降曲线）、**`自选曲线`**（完全由自选 `libplacebo` 曲线掌控）。
- **其他稳定性与兼容性小修复**：修复热重启偶发 Wi-Fi 扫不到网不重连、GPU→VPP 热切闪屏、TV-LED 精算模式输入色域缺失、T7 `hdmirx` EMP/VSIF 切源残留与多项细节优化。详情见 [docs/CANDIDATE-09.2-beta.md](docs/CANDIDATE-09.2-beta.md)。

## Candidate-09.0-beta 公测版新增要点（三色域自动匹配 · 双引擎 `.cube` 3D-LUT 校色系统）

- **按末端显示设备 EDID 独立记忆三色域校色槽位（`BT.709` / `DCI-P3` / `BT.2020`）+ 实时 A/B 总开关**：
  - **SDR 原生直通自动生效（0 帧延迟，含 HDCP 加密流媒体）**：普通 SDR 菜单与 SDR 电影（`BT.709` / `BT.601`）自动调用 **`BT.709` 校色表**（经内核 VPP 硬件 `17³` 直通引擎）；`SDR BT.2020` 原生直通自动调用 **`BT.2020` 校色表**。
  - **GPU `81³` 与 VPP `SDR` 动态映射自动接力「映射输出色域」**：先由 `libplacebo` 完成动态色调映射与感知色域缩限，再自动跟随当前「映射输出色域」调用对应的 **`BT.709`**、**`DCI-P3`** 或 **`BT.2020`** 槽位（GPU `81³` 单遍 `FP32` 四面体融合烘焙零二次量化；VPP 映射走 `149 点 1D OETF + 17³ 色彩残差` 双级硬件引擎）；切换映射输出色域时同帧无感换表。
  - **空槽位自动安全旁路 + HDR/DV 直通 `0 ms` VSYNC 硬门控**：未导入表的槽位自动无损旁路，绝不错套其他色域表；所有 HDR / 杜比视界原生直通与 VPP `HDR10（限峰）` 在内核第 0 帧 100% 硬件旁路，配合异步工作队列 SRAM 装表，切台零错色闪帧。
- **U 盘 `NAC-LUT/` 目录与网页浏览器直传**：支持从外接 U 盘根目录 `NAC-LUT` 文件夹、本机 `/storage/NAC-LUT` 或局域网网页控制台分槽位导入标准 `17³ ~ 65³` `.cube` 文件并独立设定 Gamma 基准（`自动识别 / BT.1886 / Gamma 2.2 / Gamma 2.4`）。详情见 [docs/CANDIDATE-09.0-beta.md](docs/CANDIDATE-09.0-beta.md)。

## Candidate-08.3 修复与优化要点（VPP 限峰菜单色彩修复 & 81³ 档位自适应回升）

- **修复 VPP「HDR10（限峰）」输出模式下 OSD 菜单呈绿色偏色的问题**：修正内核 `nac_vpp_tmo.c` 对 `OSD1_HDR2_CTRL`（`0x38a0` bit 13 `mtx_on`）的寄存器极性误写，保持 `amcsc_pip.c` 预设的 `HDR_BYPASS`（`bit 13 = 0`）与 `MATRIXI` `+512` 色度零点偏置，恢复 VPP `HDR10（限峰）` 模式下 OSD 正常色彩。
- **优化 GPU `81³` 智能双档帧预算护卫（防切镜误降档 + 带死区自动无感回升）**：画面明暗渐变或切镜头触发 `81³` 3D LUT 重建帧时自动扣除 `5.0 ms` 瞬态算表开销，并将超预算门限收紧为连续 6 帧稳态超过 `周期 - 1.5 ms`（消除普通宽银幕电影误降档）；遇到满画幅 `16:9` IMAX 重胶片颗粒镜头临时保底降档后，镜头回落至安全恢复线（`预算 - 9.7 ms`）稳定 48 帧（约 2 秒）即**自动无感升回满血 `FP32` 四面体插值档**，零乒乓跳变。详情见 [docs/CANDIDATE-08.3.md](docs/CANDIDATE-08.3.md)。

## Candidate-08.2 升级要点（12-bit GPU 精算管线升级 & 按显示设备自动映射）

- **GPU `81³` 影院引擎 12-bit 全链路精度升级（Mali-G52 真机实测验证）**：
  - **`FP32` 四面体 3D LUT 插值（`4× texelFetch` + `sampleVolume`）**：绕过 Mali-G52 硬件三线性采样器的 `FP16` 截断瓶颈，亮部 12-bit 灰阶码值完整率从 **49.8% 提升至 100%**，中性灰阶跨通道偏色串扰从 **`6.00 LSB` 归零至 `0.000 LSB`**，高饱和肤色/色彩误差降低 **43.4%**，且 `4K24` 实测耗时比硬件三线性更快（`25.66 ms` vs `26.99 ms`）。
  - **智能双档帧预算护卫**：`4K 23.976/24/25p` 与 `1080p/2K ≤30p` 自动启用满精度四面体档；`4K 29.97/30p`、4K 呼出 OSD 期间或连续帧耗时逼近预算时自动无感切回快速三线性档。
  - **4 倍 `libplacebo` 内部色调曲线采样密度（`lut_size = 1024`）+ `GL_RGBA32F` 实时 3D LUT 上传**，配合 `10-bit HDR10/10+` 与 `12-bit LLDV` 双路径 **`4:2:2 → 4:4:4` 共址水平色度线性插值** 及严密 4 通道 `reuse_equal` 复用判定，消除高对比红/蓝边缘锯齿与微弱渐变断层。
- **新增「默认处理模式」（`原生直通` / `自动映射`，按末端显示设备 EDID 独立记忆）**：
  - 支持在 TV OSD 与网页控制台按每台显示设备独立设定入片默认走 `原生直通` 还是 `自动映射`（例如投影仪设为默认自动映射，电视保持默认原生直通）。
  - 开启 `自动映射` 后，所有可映射的 `HDR10 / HDR10+ / LLDV / HLG / HDR Vivid`（含 GPU `81³` 与 VPP `50/60p`、HDCP 加密流媒体/碟机）入片第 0 帧自动进入映射并一步锁定目标色度与位深；**所有 SDR（`8/10/12-bit`、`RGB/YUV`）100% 保持原生直通**（注：`08.2` 时杜比视界 `TV-LED` 保持直通，自 **`Candidate-09.2-beta` 起 `TV-LED` 已全面纳入 RPU 自动映射**）；观影中途手动切回 `原生直通` 自动建立本场防打架闩锁，退回 SDR 菜单自动复位。
- **包含 Candidate-08.1 全平台播放器与老旧显示设备兼容性加固**：修复 `25p LLDV` 流媒体黑屏循环与 `25→50Hz` 倍频回退，新增 `HDR Vivid (CUVA)` 与 `1080i` 硬件去隔行，支持 `720p/WXGA/2K/1080p/VESA/DVI` 4 级逐行兜底、同分辨率 `RGB ↔ YUV` 切换防绿屏、直通 1:1 位深跟随及按显示设备记忆 EDID 注入。详情见 [docs/CANDIDATE-08.2.md](docs/CANDIDATE-08.2.md)。

## Candidate-08 架构大更新要点

- **双擎半自动混合动态映射（`VPP 低延迟模式` 三档全局策略）**：
  - **Mali-G52 GPU `81³` 精算引擎（`自动` 模式默认优先）**：非加密、`≤ 30 fps`、`YUV422`（`4K / 2K / 1080p`）下的 `HDR10`、`HDR10+` 与 `12-bit LLDV（wire12）` 100% 保留原 `libplacebo` 逐帧场景亮度统计 + `81³` 3D LUT + `AFBC 32×8` 满精度影院基线。
  - **Amlogic T7 VPP `VD1_HDR2` 12-bit 硬件实时引擎（`0%` GPU 占用、`~8–15 ms` 超低延迟）**：自动接管 **`4K50/59.94/60` 与 `2K/1080p50/60` 高帧率 HDR**、**HDCP 1.4 / 2.2 加密片源（`24p–60p`）**、**`HLG`** 及 **`RGB / YUV444 / YUV420` 逐行 HDR**；提供 `自动（81³ 优先）`（默认）、`自动（含 ALLM 游戏联动）`、`强制开启` 三档切换。
- **100% 原生 `libplacebo v7.387.0` 硬件色表生成与 4 项 VPP 专属动态菜单**：纯 CPU `nac_vpp_build_blob()` 实时构建 `48,224` 字节双缓冲 `VPP8` 色表（含低亮度投影 `exposure_k` 防截断增益）；仅在 VPP 引擎激活时动态显示 **VPP 输出动态范围**（`SDR` / `HDR10 限峰`）、**高光色彩倾向**（`鲜艳保色` / `电影自然` / `胶片通透`）、**动态适应速度**（`标准` / `沉稳防闪烁` / `敏捷响应`，含 `42%` L1 单帧切镜重置）与 **帧率同步锁相 (Genlock)**（GPLv2 `HPLL_CTRL1` 小数分频 PI 伺服）。
- **双引擎实机验证的零花屏 `色域缩限` 热切换**：彻底修复 VPP（`VD1_HDR2` `gmt_bit_mode=1` `256=1.0`、精确 D65 行和=256、`MATRIXO`/`CGAIN_COEF` 2020/709 同步）与非 VPP GPU `81³`（`OSD1_HDR` `MATRIXI_EN_CTRL` 同 VSYNC 原子保护 + 逐帧零开销载体护卫）在观影中实时切换 `跟随显示设备 / BT.709 / DCI-P3 / 强制 BT.2020` 时的花屏问题。
- **全尺寸 16 行无滑块 OSD 与自然两行提示**：OSD 升级为 `1632×528`（4K 下 `3264×1056`）全量直出布局，彻底消除横向字体挤压，长说明支持中英文自然两行折行无截断。
- **投影开关机 / 长时待机 HPD 脉冲恢复与 OSD 防假死自愈**：在 C 控制器、`settings-display` 与 Python 交接层加入 DRM Primary Plane `alpha=65535` 与残留叠加层双层幂等自愈；下游 HPD 脉冲/断连期间优雅退出（零 `skip_initial` 锁死）；无缝跨索尼短脉冲与爱普生数小时 `HPD=0` 关机保持 `81³` / `VPP` 映射状态，退回 SDR 菜单自动防误映射。
- **完整继承 Candidate-03 → Candidate-07 全部基础能力**：`1080p / 2K（2560×1440）/ 4K` 多分辨率末端适配、原生直通格式自适应、`音画同步（CEC+EDID）`（自动按 VPP `15 ms` / GPU `175 ms` 合成静态延迟）、高速切模与细粒度 Web 控制台锁。完整技术审计与哈希清单见 [docs/CANDIDATE-08.md](docs/CANDIDATE-08.md)。

## 当前信号路由表（`Candidate-09.2-beta` / `Candidate-08.3`）

| Cube 的 HDMI IN 实际收到 | 生效引擎与可用路径（`自动` 模式） |
|---|---|
| SDR 菜单、SDR 电影 | 原生直通路径，按末端 EDID 自动协商匹配的 RGB / YUV 格式与位深（严格关闭色调映射；在 `09.x-beta` 下导入对应色域 `.cube` 后，自动经内核 VPP `17³` 直通引擎激活 `BT.709` / `SDR2020` 物理校色）。 |
| 非加密 `24–30 fps` `YUV422` HDR10 / HDR10+（`4K / 2K / 1080p`） | 原生直通，或 **GPU `81³`** 逐帧动态映射到 SDR（`BT.2020 / DCI-P3 / BT.709`，`10-bit` 或 `8-bit` 抖动，`09.x-beta` 单遍融合 `.cube` 3D-LUT）；HDR10+ 支持片源自带曲线或手选 `libplacebo` 曲线。 |
| 非加密 `24–30 fps` LLDV 4:2:2 12-bit（`4K / 2K / 1080p`） | `dv_vdin` 原生 12-bit 直通，或 **GPU `81³`** 逐帧动态映射到 SDR（等分辨率 `12-bit` 满精度载体，或 `10-bit / 8-bit` 兼容输出，`09.x-beta` 单遍融合 `.cube` 3D-LUT）。 |
| **TV-LED Dolby Vision**（标准 `RGB 8-bit` 隧道或 `10/12-bit 4:4:4` 容器） | 原生杜比隧道直通，或 **全链路内嵌 RPU 动态映射（`Candidate-09.2-beta`）**：非加密 `≤25p` 走 **GPU `97³` `FP32` 四面体 RPU 映射**（`29.97/30p` 为 `81³ RPU 映射`）；`50/60p`、HDCP 1.4/2.2 加密或强制 VPP 走切镜即时同步的 **VPP `RPUL` 12-bit 硬件 RPU 映射**（支持 `杜比基准 / 混合旗舰 / 自选曲线` 与 `L2/L8` 调色师微调）。*（`Candidate-08.3` 稳定版中保持原生直通。）* |
| **HDCP 1.4 / 2.2 加密** HDR10 / HDR10+ / HLG / LLDV / TV-LED DV（`24–60 fps`） | 合规 HDCP 中继直通，或 **VPP `VD1_HDR2` 12-bit** 硬件实时动态映射（`~8–15 ms`，下游合规重加密输出，`09.x-beta` 支持 `149 点 + 17³` 硬件 3D-LUT 校色）。 |
| **`4K50/59.94/60` 高帧率**、**`HLG`**、**`RGB / YUV444 / YUV420`** HDR 或 **ALLM** | 原生直通，或 **VPP `VD1_HDR2` 12-bit** 硬件实时动态映射（`4K50/60` 与 `4K24 LLDV/TV-LED` 输出 `YUV 4:2:2 12-bit`，`4K24 HDR10` 输出 `YUV 4:4:4 10-bit`）。 |

![按 HDMI 实际输入选择原生直通或动态映射路径，中英对照。](docs/routes.png)

## 推荐使用方式

1. 使用已满足 USB 启动条件的第三代 Fire TV Cube（gazelle），前置条件参考 [XDA 刷机原帖](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/) 与 [CoreELEC 硬件帖](https://discourse.coreelec.org/t/firetv-3rd-gen-cube-soc-t7-pop1-g-a311d2-variant/59617)。
2. 如需 **TV-LED 杜比视界内嵌 RPU 动态映射 + 三色域 `.cube` 3D-LUT 校色**，从 [Candidate-09.2-beta 发行页](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-09.2-beta) 下载 `NIGHT-ARC-Candidate-09.2-beta-full.zip`；如仅需无校色稳定基线，从 [Candidate-08.3 发行页](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-08.3) 下载 `NIGHT-ARC-Candidate-08.3-full.zip`。核对 `checksums/` 下的 SHA-256 后，用 [Rufus](https://rufus.ie/zh/) 写入备用 U 盘（写入会清空所选 U 盘，请仔细核对盘符）。
3. 推荐接线：**播放器 → AV 功放 → Cube HDMI IN；Cube HDMI OUT → 投影或电视**。开机后在同一局域网浏览器直接访问 OSD 显示的 IPv4 地址（HTTP 默认 80 端口，无访问码）。
4. 播放 HDR10、HDR10+、HLG 或杜比视界（`TV-LED` / `LLDV`）影片，在「画面处理」开启「逐帧映射」（投影用户可将「默认处理模式」设为 `自动映射`），按实际幕面填入峰值亮度、黑位亮度并选择目标色域（有校色表时可在 `3D-LUT 校色表` 按色域槽位导入 `.cube`）；「VPP 低延迟模式」默认保持「自动（`97³ / 81³` 优先）」即可自动兼顾影院精算与高帧率 / HDCP 加密片源。
5. 若后端为不支持杜比视界的投影仪且希望让前端播放器输出杜比视界交由 NIGHT ARC 映射，可在 `EDID 注入 DV` 中优先选择 **`TV-LED`**（`09.2-beta` 推荐，传输完整内嵌 RPU 元数据）或 **`LLDV`**（老旧分配器兼容回退），并按需开启 `HDR10 / HDR10+` 注入。

## 邀请实测与反馈

欢迎使用 CoreELEC、芝杜、HTPC 以及 Apple TV、正版 4K 蓝光碟机、Android TV 流媒体盒子等各类播放源，搭配爱普生／索尼／JVC／DLP 投影（尤其是 `1080p`、`2K 2560×1440` 或老款 `BT.709` 显示设备）与杜比电视的朋友反馈实测情况。遇到异常时可先在网页控制台点击标记并导出诊断 ZIP（公开发帖前请留意检查日志中的局域网/设备标识），通过 [GitHub Issues](https://github.com/Usher-LiD/NIGHT-ARC/issues)、Pull Request 或邮件 [dingli90@hotmail.com](mailto:dingli90@hotmail.com) 交流。

维护者：Usher-LiD

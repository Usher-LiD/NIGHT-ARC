# NIGHT ARC

[English](README.md) · [Candidate-07 更新说明](docs/CANDIDATE-07.md) · [开发环境与许可证](docs/DEVELOPMENT.md) · [反馈问题](https://github.com/Usher-LiD/NIGHT-ARC/issues)

NIGHT ARC 将第三代 Amazon Fire TV Cube（gazelle）的 HDMI 输入改造为独立家庭影院 HDMI 视频处理器，面向“功放负责音频、Cube 负责视频”的投影与电视系统。你可以保留原始信号直通，也可以对 HDR 电影开启 `libplacebo` 逐帧动态色调映射，在同一个镜头实时切换曲线与目标色域，并从 OSD 或局域网网页控制台查看实际 HDMI 输出状态。

![推荐接线：播放器到功放，功放到 Cube HDMI IN，Cube HDMI OUT 到显示设备。图中附英文。](docs/wiring.png)

**完整刷机镜像下载（Candidate-07）**　经 CoreELEC 团队同意，现已在 [Candidate-07 发行页](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-07) 直接提供完整刷机包 **`NIGHT-ARC-Candidate-07-full.zip`**。解压得到 `NAC-20261217-Candidate-07.img`（[SHA-256 校验值](checksums/NAC-20261217-Candidate-07.img.sha256)），使用 [Rufus](https://rufus.ie/zh/) 直接写入备用 U 盘即可启动（启动分区已内置匹配版本的 `/flash/dovi.ko`，无需刷盘后手动拷文件）。

> **重要限制说明 —— 不支持 HDCP 加密信号（无法适用）**：NIGHT ARC 的 HDMI IN **不支持 HDCP 加密信号**。任何强制开启 HDCP 输出的前端设备或系统（例如 Apple TV、各类商业流媒体盒子/棒、强制开启 HDCP 1.4/2.2 的原生 Android TV 系统、以及播放加密正版碟片的商业蓝光机）**均无法适用**，接入后会出现黑屏无信号或每隔约 7～8 秒因 HDCP 握手重试导致周期性黑屏闪烁。请仅使用不带 HDCP 加密的本地播放源（如 CoreELEC 播放器、HTPC 或输出非加密信号的本地硬盘播放器）。

## Candidate-03 → Candidate-07 主要更新

- **开箱即刷完整镜像包**：直接提供内置 `/flash/dovi.ko` 的完整 Rufus `.img` 压缩包（已抹零脱敏开发测试用 EDID 样本序列号）。
- **原生直通格式自适应与 4K50/60 修复**：按末端显示设备 EDID、`dc_cap` 与 TMDS 带宽自动协商直通输出色彩空间（`RGB / YUV444 / YUV422 / YUV420`）与色深（`8/10/12-bit`），解决 RGB/YUV 错配黑屏；修复 `4K50/60 YUV420` 水平像素折半识别；新增**碟机 1080p HDR 兼容**开关与内核 `nac_phy_diag` 失锁现场诊断接口。
- **1080p / 2K（`2560×1440`）/ 4K 多分辨率末端适配**：上游合成 EDID 自动按末端最高分辨率封顶（避免双重缩放）；内核补齐 `2560×1440p24/25/30/50/60` 时序与按需动态分配的 VDIN 采集池（1080p 下 CMA 内存占用降低 75%），支持 DRM `plane 44` 硬件缩放输出。
- **四档 SDR 映射色域缩限（观影中零黑屏热切换）**：支持 **跟随显示设备**、**BT.709**、**DCI-P3**（原生满量程 D65 P3 直出）、**强制 BT.2020** 四档实时切换，8-bit 末端自动启用有序抖动消除色带。
- **双通道 `音画同步（CEC+EDID）`**：在 CEC 动态音频延迟广播（DALS）基础上，同步向上游合成 EDID 注入静态 `Video_Latency`，兼顾主流功放、前端双 HDMI 音画分离及光纤/同轴直出场景，并在界面实时显示**建议前端音频延迟**。
- **切模黑屏收敛、并发锁解耦与重握手恢复（Candidate-07）**：`1.0s` 待机 UI 宽限窗口消除进退片虚假桌面闪切；LLDV `display.so` 单次原子 DRM modeset 合并 + 后台异步 vblank 测频（省去 `~1.08s` 同步等待）；Web 控制台拆分为细粒度锁（蓝牙扫描/写 EDID 期间状态轮询从 `8s+` 降至 `< 75 ms`）；修复 LLDV / HDR10 / HDR10+ 观影途中开关音画同步或重新握手后“逐帧映射”置灰与掉回直通的问题。详见 [docs/CANDIDATE-07.md](docs/CANDIDATE-07.md)。

## 当前信号路由表（`Candidate-07`）

| Cube 的 HDMI IN 实际收到 | 可用路径 |
|---|---|
| SDR 菜单、SDR 电影 | 原生直通路径，按末端 EDID 自动协商匹配的 RGB / YUV 格式与位深。 |
| 24–30 fps HDR10（`4K`、`2K 2560×1440`、`1080p`，含播放器已转 HDR10 的 DV） | 原生直通，或 `81³` 逐帧动态映射到 SDR（按末端与设置输出 `BT.2020 / DCI-P3 / BT.709`，`10-bit` 或 `8-bit` 抖动）。 |
| 带有效动态元数据的 HDR10+ | 逐帧动态映射：可优先采用片源自带动态曲线，也可手动指定 `libplacebo` 曲线（与普通 HDR10 独立记忆）。 |
| Player-led Dolby Vision，LLDV 4:2:2 12-bit（`4K`、`2K`、`1080p` @ 24–30 fps） | 原生直通，或逐帧动态映射到 SDR（等分辨率支持 `12-bit` 优先或 `10-bit / 8-bit` 兼容输出）。 |
| TV-led Dolby Vision | 原生 RGB 8-bit 杜比隧道直通（单次 modeset 切入，退片自动恢复常规属性）。 |
| `4K50 / 59.94 / 60` 等高于 30 fps 信号 | 原生直通路径（已兼容 `4K50/60 YUV420` 水平采样还原）。 |

![按 HDMI 实际输入选择原生直通或 4K24 逐帧映射，中英对照。](docs/routes.png)

## 推荐使用方式

1. 使用已满足 USB 启动条件的第三代 Fire TV Cube（gazelle），前置条件参考 [XDA 刷机原帖](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/) 与 [CoreELEC 硬件帖](https://discourse.coreelec.org/t/firetv-3rd-gen-cube-soc-t7-pop1-g-a311d2-variant/59617)。
2. 从 [Candidate-07 发行页](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-07) 下载 `NIGHT-ARC-Candidate-07-full.zip`，核对解压后 `NAC-20261217-Candidate-07.img` 的 [SHA-256](checksums/NAC-20261217-Candidate-07.img.sha256)，用 [Rufus](https://rufus.ie/zh/) 写入备用 U 盘（写入会清空所选 U 盘，请仔细核对盘符）。
3. 推荐接线：**播放器 → AV 功放 → Cube HDMI IN；Cube HDMI OUT → 投影或电视**。开机后在同一局域网浏览器直接访问 OSD 显示的 IPv4 地址（HTTP 默认 80 端口，无访问码）。
4. 播放 24p HDR10、HDR10+ 或 LLDV 影片，在「画面处理」开启「逐帧映射」，按实际幕面填入峰值亮度、黑位亮度并选择映射曲线与目标色域（默认「跟随显示设备」即可自动匹配 BT.2020 / P3 / BT.709）。
5. 初次使用建议保持手动 EDID 注入关闭；仅在前端播放器需要强制声明 LLDV / HDR10 / HDR10+ 时再按需开启。注意：NIGHT ARC 不支持任何带 HDCP 加密的输入信号，若双系统盒子在原生 Android TV 下出现周期性黑屏闪烁（安卓系统强制开启 HDCP），请切换至 CoreELEC 系统使用。

## 邀请实测与反馈

欢迎使用 CoreELEC 盒子、芝杜、HTPC 等非 HDCP 播放源，以及爱普生／索尼／JVC／DLP 投影（尤其是 `1080p`、`2K 2560×1440` 或老款 `BT.709` 显示设备）与杜比电视的朋友反馈实测情况。遇到异常时可先在网页控制台点击标记并导出诊断 ZIP（公开发帖前请留意检查日志中的局域网/设备标识），通过 [GitHub Issues](https://github.com/Usher-LiD/NIGHT-ARC/issues)、Pull Request 或邮件 [dingli90@hotmail.com](mailto:dingli90@hotmail.com) 交流。

维护者：Usher-LiD

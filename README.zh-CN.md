# NIGHT ARC

[English](README.md) · [开发环境与许可证](docs/DEVELOPMENT.md) · [反馈问题](https://github.com/Usher-LiD/NIGHT-ARC/issues)

NIGHT ARC 把第三代 Amazon Fire TV Cube（gazelle）的 HDMI 输入用作家庭影院视频处理器。我最初为投影环境开发它：功放处理音频，Cube 处理视频。你可以保留片源原有输出，也可以对兼容的 HDR 电影开启 libplacebo 逐帧映射，在同一个镜头比较曲线，并从 OSD 查看 HDMI 的实际输出。

![推荐接线：播放器到功放，功放到 Cube HDMI IN，Cube HDMI OUT 到显示设备。图中附英文。](docs/wiring.png)

**Windows 下载**　解压 [Candidate-03 一键制镜工具](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-03-windows-builder)，双击 **Build.cmd**。工具会从 CoreELEC 官方下载原盘并校验，在本地生成供 Rufus 写入的 IMG。[中文制镜说明](tools/image-builder/README.zh-CN.md)

## Candidate-03 的实测范围

| Cube 的 HDMI IN 实际收到 | 可用路径 |
|---|---|
| SDR 菜单、SDR 电影 | 原生视频路径。部分电脑或菜单分辨率会选用不同的输出时序。 |
| 4K23.976/24 HDR10，包括播放器已转为 HDR10 的 DV | 原生 HDR 或逐帧映射。已验证的 HDR10 路径输出 10-bit SDR / BT.2020。 |
| 带有效动态元数据的 HDR10+ | 可优先采用片源自带曲线，也可手选 BT.2390 等 libplacebo 曲线。普通 HDR10 的曲线独立保存。 |
| 4K24 Player-led Dolby Vision，LLDV 4:2:2 12-bit | 可原生直通，也可映射到 SDR。普通 Player-led 和外挂 CE 的 VP 模式均做过实测；可按显示设备选择 12-bit 或 10-bit 映射输出。 |
| TV-led Dolby Vision | 走 RGB 8-bit 杜比隧道，保留 TV-led 信令。在兼容电视上已目视确认进入杜比视界、颜色正常。 |
| 4K50、59.94、60 等高帧率 | 超过 30 fps 走原生路径。一次蓝光机 4K50 现场出现反复失锁；外挂 CE 在相同时序下连续 120.9 秒保持锁定。 |

![按 HDMI 实际输入选择原生直通或 4K24 逐帧映射，中英对照。](docs/routes.png)

4K 电影映射采用 libplacebo 场景统计和 81³ 色表。GPU 完成读帧并收到围栏确认后才归还采集槽，OSD 叠在影片上。HDMI 显示的 12-bit 指链路传输格式，面板自身精度需要另行确认。当前优先适配 4K 家庭影院设备。下一版计划增加色域缩限与老设备支持，重点是 1080p、8-bit、BT.709。欢迎就如何按末端能力选择输出提建议。

**杜比模块。** Rufus 写盘完成后，将下面的附件重命名为 `dovi.ko`，复制到 U 盘启动分区，与 `kernel.img` 放在同一层。已确认下载文件与 Candidate-03 实测原盘里的模块逐字节一致。[从 CoreELEC 下载 dovi.ko](https://discourse.coreelec.org/uploads/short-url/wJROeCGU0FOTRm8FsZ0MoO9ZF5G.ko) · [刷盘后安装步骤和 SHA-256](docs/NIGHT-ARC-Candidate-03-README.md)

## 推荐使用方式

1. 使用已具备 USB 启动条件的第三代 Cube。先按 [XDA 刷机原帖](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/) 核对机型、固件和 USB 启动条件。[CoreELEC 硬件帖](https://discourse.coreelec.org/t/firetv-3rd-gen-cube-soc-t7-pop1-g-a311d2-variant/59617) 也可核对机型及原帖出处。本项目实测采用 U 盘启动。
2. 生成公开版 IMG 后，请比对[公开制镜版 SHA-256](checksums/NIGHT-ARC-Candidate-03-public-no-dovi.img.sha256)。用 [Rufus](https://rufus.ie/zh/) 将整盘 `.img` 写入备用 U 盘。写入会清除目标盘，请核对盘符和容量。镜像的公开分发状态见[开发与许可说明](docs/DEVELOPMENT.md)。
3. 推荐接线为 **播放器 → 功放 → Cube HDMI IN；Cube HDMI OUT → 投影或电视**。排查问题可先让播放器直连 Cube。首次使用有线 DHCP 最方便；在同一可信局域网内，浏览器直接输入 OSD 显示的 IP。网页使用 HTTP 默认 80 端口，无访问码。
4. 先确认原生直通正常，再播放熟悉的 4K24 HDR 片段，进入「画面处理」，待「逐帧映射」可用后按确定。在广色域设备上核对输出是否变为 **SDR / BT.2020**。比较曲线时固定在同一帧、关闭外部播放器的暂停变暗，保持显示设备设置一致。幕面亮度峰值和黑位优先填实测值。
5. 初次使用让 EDID 注入保持关闭。注入只改变向播放器声明的接收能力，逐帧映射由独立开关控制。热插拔后无画面时，先在网页上标记故障，再试「重新握手」。

## 邀请实测与修复

开发环境是 Windows、WSL2 Ubuntu 24.04 和 AArch64 CoreELEC 构建树，常用第三代 Cube、外挂 CoreELEC 和飞利浦 27M2N6800ML。具体版本、板上验收与待验证项见[开发说明](docs/DEVELOPMENT.md)。

特别欢迎有蓝光机、芝杜等其他播放器、爱普生／索尼／JVC 投影或杜比视界电视的朋友参与。请附播放器、功放、显示设备型号及固件、HDMI 接线顺序、片源格式、OSD 输入与输出，并写清进片、退片或重新接线时屏幕上发生了什么。尽量在故障发生时用网页标记，再导出诊断 ZIP。公开前请检查日志中的网络和设备标识。欢迎提交修复、复测结果或设计建议。可发 [GitHub Issue](https://github.com/Usher-LiD/NIGHT-ARC/issues)、Pull Request，或联系 [dingli90@hotmail.com](mailto:dingli90@hotmail.com)。

维护者：Usher-LiD

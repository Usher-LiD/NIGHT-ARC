# NIGHT ARC

[简体中文](README.zh-CN.md) · [Development and licenses](docs/DEVELOPMENT.md) · [Report a problem](https://github.com/Usher-LiD/NIGHT-ARC/issues)

NIGHT ARC turns the HDMI input of a third-generation Amazon Fire TV Cube (gazelle) into a home-theater video processor. I built it for a projector setup where the AVR already handles audio. You can keep the original video signal or use libplacebo to tone-map a compatible HDR movie to SDR, compare curves on the same shot, and watch the actual HDMI output format in the on-screen display.

![A player feeds the AVR; video passes through the Cube to the display while the AVR handles audio. English and Chinese wiring diagram.](docs/wiring.png)

**Windows download.** Extract the [Candidate-03 Windows builder](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-03-windows-builder) and double-click **Build.cmd**. It downloads the official CoreELEC base, verifies it, and produces the Rufus image locally. [Step-by-step instructions](tools/image-builder/README.md)

## What Candidate-03 does

| Signal arriving at HDMI IN | Available path |
|---|---|
| SDR menus and SDR films | Native video path. The output timing can differ from the input for some PC/menu modes. |
| 4K23.976/24 HDR10, including a source that already converts DV to HDR10 | Native HDR or frame-by-frame HDR-to-SDR mapping. The tested HDR10 path delivers 10-bit SDR / BT.2020. |
| HDR10+ with dynamic metadata actually transmitted | Source-authored curve when available, or select a libplacebo curve such as BT.2390. The regular HDR10 curve is stored separately. |
| Player-led Dolby Vision, 4K24 LLDV 4:2:2 12-bit | Native path or mapped SDR. Both ordinary Player-led and the tested external CE VP mode have been exercised. Select 12-bit or 10-bit mapped output to suit the display. |
| TV-led Dolby Vision | Native RGB 8-bit Dolby tunnel with TV-led signaling. A compatible television entered Dolby Vision and displayed correct colors. |
| High-frame-rate movies, including 4K50/59.94/60 | Native path above 30 fps. At 4K50 one Blu-ray player chain repeatedly lost HDMI input lock. External CE at the same timing stayed locked for 120.9 s. |

![Routing by received HDMI signal. Native and 4K24 mapping paths with bilingual labels.](docs/routes.png)

The 4K movie path uses libplacebo scene statistics and an 81³ lookup table. The GPU reads the capture buffer and releases it after its fence completes. The displayed OSD stays above the film. An HDMI 12-bit mode describes the signal on that link; it does not certify the precision of a display panel. The project targets 4K home-theater displays. Automatic gamut reduction and support for legacy 1080p/8-bit/BT.709 displays are planned for the next version. Feedback on how to select output capabilities is welcome.

**Dolby module.** After Rufus finishes, rename the linked file to `dovi.ko` and copy it beside `kernel.img` on the USB boot partition. The download matches the Candidate-03 reference module byte for byte. [Download dovi.ko from CoreELEC](https://discourse.coreelec.org/uploads/short-url/wJROeCGU0FOTRm8FsZ0MoO9ZF5G.ko) · [USB instructions and SHA-256](docs/NIGHT-ARC-Candidate-03-README.md)

## Recommended first run

1. Use a third-generation Cube prepared for USB boot. Check firmware eligibility and the device-specific USB instructions in the [original XDA guide](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/). The [CoreELEC hardware thread](https://discourse.coreelec.org/t/firetv-3rd-gen-cube-soc-t7-pop1-g-a311d2-variant/59617) also identifies the board and links the guide. This project tested USB boot.
2. Build the public image and compare its SHA-256 with the [public builder checksum](checksums/NIGHT-ARC-Candidate-03-public-no-dovi.img.sha256). Write the whole `.img` to a spare USB drive with [Rufus](https://rufus.ie/). Check the destination carefully; writing the image erases that drive. The status of binary distribution is documented in [Development and licenses](docs/DEVELOPMENT.md).
3. Connect the player's HDMI output to the AVR, the AVR's display output to **Cube HDMI IN**, and **Cube HDMI OUT** to the projector or TV. For diagnosis, connect the player straight to the Cube. Ethernet with DHCP is the easiest first connection. Open the IP shown on the OSD in a browser on your trusted LAN. The console uses HTTP on port 80 without an access code.
4. Start with native video. Play a familiar 4K24 HDR scene, open **Picture Processing**, then select frame-by-frame mapping once it becomes available. On a wide-gamut display check for **SDR / BT.2020** on output. For a curve comparison, keep the same frame and screen settings; disable dim-on-pause on the external player. Set screen peak luminance and black level to measured values when available.
5. Leave EDID injection off initially. Enabling it changes what the **player is told it may send**. The mapping control determines what the Cube does with the incoming signal. For a failed hot-plug, mark the incident in the console first, then try the HDMI re-handshake action.

## Test coverage and contributions

Development used Windows, WSL2 Ubuntu 24.04, an AArch64 CoreELEC build tree, a Fire TV Cube 3 and an external CoreELEC player. Most repeatable bench work used a Philips 27M2N6800ML. Candidate-03 USB boot and re-handshake results, renderer details, and outstanding tests are described in the [development notes](docs/DEVELOPMENT.md). A successful test with one display is not a compatibility claim for another.

I'd especially welcome reports from Blu-ray players, Zidoo and other media players, Epson/Sony/JVC projectors and Dolby Vision TVs. Please include player and display model/firmware, AVR and HDMI order, source format, the OSD input and output, and exactly what you saw on entry, exit or reconnect. If possible mark the incident in the web console when it occurs and export the diagnostic ZIP. Review logs for network/device identifiers before posting. Fixes, test results and design suggestions are welcome via [GitHub Issues](https://github.com/Usher-LiD/NIGHT-ARC/issues), a pull request, or [email](mailto:dingli90@hotmail.com).

Maintainer: Usher-LiD · dingli90@hotmail.com

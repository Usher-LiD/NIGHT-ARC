#!/usr/bin/env python3
"""Deterministically enable T7 HDCP 1.4/2.2 Repeater properties in gazelle DTB."""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


def patch_dts(dts_text: str) -> str:
    # 1. Enable repeater_tx = <0x01> in amhdmitx node.
    m_tx = re.search(r"(\tamhdmitx\s*\{[^}]*?\tenable_hdr10plus\s*=\s*<0x01>;\n)", dts_text, re.S)
    if not m_tx:
        raise ValueError("amhdmitx node with enable_hdr10plus not found in DTS")
    block_tx = m_tx.group(1)
    if "repeater_tx" not in dts_text[m_tx.start():m_tx.end() + 400]:
        dts_text = dts_text[:m_tx.end()] + "\t\trepeater_tx = <0x01>;\n" + dts_text[m_tx.end():]
    else:
        dts_text = re.sub(
            r"(\tamhdmitx\s*\{[^}]*?\trepeater_tx\s*=\s*)<0x[0-9a-fA-F]+>(;)",
            r"\g<1><0x01>\2",
            dts_text,
            count=1,
            flags=re.S,
        )

    # 2. Enable repeat = <0x01>; rpt_only_mode = <0x00>; in hdmirx node.
    m_rx = re.search(
        r"(\thdmirx\s*\{[^}]*?\trepeat\s*=\s*)<0x[0-9a-fA-F]+>(;\s*\n\s*rpt_only_mode\s*=\s*)<0x[0-9a-fA-F]+>(;)",
        dts_text,
        re.S,
    )
    if not m_rx:
        raise ValueError("hdmirx repeat/rpt_only_mode properties not found in DTS")
    dts_text = (
        dts_text[:m_rx.start()]
        + m_rx.group(1)
        + "<0x01>"
        + m_rx.group(2)
        + "<0x00>"
        + m_rx.group(3)
        + dts_text[m_rx.end():]
    )
    return dts_text


def build_dtb(base_dtb: Path, out_dtb: Path, dtc_bin: Path, out_patch: Path | None = None) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        base_dts = work / "gazelle.dts.orig"
        new_dts = work / "gazelle.dts"
        subprocess.run(
            [str(dtc_bin), "-q", "-I", "dtb", "-O", "dts", "-o", str(base_dts), str(base_dtb)],
            check=True,
        )
        orig_text = base_dts.read_text(encoding="utf-8")
        patched_text = patch_dts(orig_text)
        new_dts.write_text(patched_text, encoding="utf-8")
        out_dtb.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [str(dtc_bin), "-q", "-I", "dts", "-O", "dtb", "-o", str(out_dtb), str(new_dts)],
            check=True,
        )
        # Readback verification
        verify_dts = subprocess.check_output(
            [str(dtc_bin), "-q", "-I", "dtb", "-O", "dts", str(out_dtb)],
            text=True,
        )
        if "repeater_tx = <0x01>;" not in verify_dts:
            raise ValueError("DTB verification failed: repeater_tx missing")
        if "repeat = <0x01>;" not in verify_dts or "rpt_only_mode = <0x00>;" not in verify_dts:
            raise ValueError("DTB verification failed: hdmirx repeat/rpt_only_mode mismatch")
        if out_patch is not None:
            diff = subprocess.run(
                ["diff", "-u", "--label", "a/gazelle.dts", "--label", "b/gazelle.dts", str(base_dts), str(new_dts)],
                capture_output=True,
                text=True,
            )
            if diff.returncode not in (0, 1):
                raise ValueError(diff.stderr)
            out_patch.write_text(diff.stdout, encoding="utf-8")


def _default_dtc_path() -> Path:
    env_dtc = os.environ.get("NAC_DTC", "").strip()
    if env_dtc:
        return Path(env_dtc)
    env_tc = os.environ.get("NIGHT_ARC_CE_TOOLCHAIN", "").strip()
    if env_tc:
        cand = Path(env_tc) / "bin" / "dtc"
        try:
            if cand.is_file():
                return cand
        except OSError:
            pass
    sys_dtc = shutil.which("dtc")
    if sys_dtc:
        return Path(sys_dtc)
    repo_root = Path(__file__).resolve().parents[2]
    sib = (
        repo_root.parent
        / "nac-recovered/cube3-v6d-build/CoreELEC/build.CoreELEC-Amlogic-no.aarch64-22/toolchain/bin/dtc"
    )
    try:
        if sib.is_file():
            return sib
    except OSError:
        pass
    return Path("dtc")


def main() -> None:
    default_dtc = _default_dtc_path()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_dtb", type=Path)
    parser.add_argument("out_dtb", type=Path)
    parser.add_argument("--dtc", type=Path, default=default_dtc)
    parser.add_argument("--write-patch", type=Path, default=None)
    args = parser.parse_args()
    build_dtb(args.base_dtb, args.out_dtb, args.dtc, args.write_patch)


if __name__ == "__main__":
    main()

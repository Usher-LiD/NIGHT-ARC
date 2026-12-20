"""Build a Rufus candidate from a clean NAC IMG with small application updates."""
import argparse
import hashlib
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


RELEASE = "/nac-file-owner/a1h-cec-20261206"
# Children must precede the manifests that record their hashes.
MANIFESTS = ("lan-console/web.sha256", "shader-cache.sha256", "candidate-player.sha256",
             "foreground.sha256", "development.sha256")
ALLOWED_BOOT_FILES = frozenset({"kernel.img", "dtb.img", "kernel.img.md5"})
_FORMATS_DIR = Path(__file__).resolve().parent.parent.parent / "tools/image-builder"
if str(_FORMATS_DIR) not in sys.path and (_FORMATS_DIR / "formats.py").is_file():
    sys.path.insert(0, str(_FORMATS_DIR))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_ext(fs, command):
    result = subprocess.run(["debugfs", "-R", command, fs], capture_output=True, check=True)
    if any(line and not line.startswith(b"debugfs ") for line in result.stderr.splitlines()):
        raise ValueError(result.stderr.decode(errors="replace"))
    return result.stdout


def validate_name(name):
    if not re.fullmatch(r"[A-Za-z0-9_./+-]+", name) or any(
            part in ("", ".", "..") for part in name.split("/")):
        raise ValueError(f"Invalid release path: {name!r}")
    return name


def manifest_entries(fs, manifest):
    result = []
    for line in read_ext(fs, f"cat {RELEASE}/{manifest}").decode("ascii").splitlines():
        if not re.fullmatch(r"[a-f0-9]{64}  .+", line):
            raise ValueError(f"Malformed line in {manifest}: {line}")
        checksum, name = line.split("  ", 1)
        path = str(Path(manifest).parent / validate_name(name))
        result.append((checksum, name, path))
    if not result or len({row[2] for row in result}) != len(result):
        raise ValueError(f"Empty manifest or duplicate entries in {manifest}")
    return result


def storage_offset(stream):
    mbr = stream.read(512)
    ptype, start, sectors = struct.unpack_from("<B3xII", mbr, 446 + 16 + 4)
    if mbr[510:] != b"\x55\xaa" or ptype != 0x83 or not start or not sectors:
        raise ValueError("Expected a NAC MBR with STORAGE in partition 2")
    if (start + sectors) * 512 != stream.seek(0, os.SEEK_END):
        raise ValueError("Unexpected data after STORAGE or truncated image")
    offset = start * 512
    stream.seek(offset + 1024 + 120)
    if stream.read(16).rstrip(b"\0") != b"STORAGE":
        raise ValueError("Unexpected ext4 label")
    return offset


def metadata(fs, name):
    data = read_ext(fs, f"stat {RELEASE}/{name}").decode("ascii")
    mode = re.search(r"Type: regular\s+Mode:\s+([0-7]+)", data)
    if not mode or not re.search(r"User:\s+0\s+Group:\s+0\b", data) or not re.search(
            r"^Links: 1\b", data, re.M) or "File ACL: 0\n" not in data:
        raise ValueError(f"Expected a single root-owned regular file without ACLs: {name}")
    return f"0{stat.S_IFREG | int(mode[1], 8):o}"


def boot_partition_bounds(stream):
    stream.seek(0)
    mbr = stream.read(512)
    btype, bstart, bsectors = struct.unpack_from("<B3xII", mbr, 446 + 4)
    if mbr[510:] != b"\x55\xaa" or btype not in (0x06, 0x0b, 0x0c, 0x0e) or not bstart or not bsectors:
        raise ValueError("Expected a FAT boot partition in MBR slot 1")
    return bstart * 512, bsectors * 512


def update_fat16_boot_files(stream, boot_origin, boot_bytes, boot_changes):
    """Deterministically replace existing root-level boot files in a FAT16 partition,
    auto-updating KERNEL.IMG.md5 when KERNEL.IMG changes, and verifying via formats.Fat."""
    from formats import Fat

    before_fat = Fat(stream, boot_origin)
    before_hashes = {name: digest(before_fat.read(name)) for name in before_fat.files}

    updates = {k.lower(): bytes(v) for k, v in boot_changes.items()}
    if any(k not in ALLOWED_BOOT_FILES for k in updates):
        raise ValueError(f"Unsupported boot file replacement: {sorted(updates)}")
    for k in list(updates):
        if k not in before_fat.files:
            raise ValueError(f"Boot file {k!r} not found in existing FAT16 root directory")
    if "kernel.img" in updates and "kernel.img.md5" not in updates and "kernel.img.md5" in before_fat.files:
        old_md5_line = before_fat.read("kernel.img.md5").decode("ascii", "replace")
        parts = old_md5_line.strip().split(None, 1)
        suffix = parts[1] if len(parts) == 2 else "target/KERNEL"
        new_md5 = hashlib.md5(updates["kernel.img"]).hexdigest()
        updates["kernel.img.md5"] = f"{new_md5}  {suffix}\n".encode("ascii")

    stream.seek(boot_origin)
    bpb = stream.read(512)
    sector, spc, reserved, num_fats, root_entries, tot16, _, fat_secs = struct.unpack_from("<HBHBHHBH", bpb, 11)
    tot32 = struct.unpack_from("<I", bpb, 32)[0]
    total_secs = tot16 or tot32
    if (sector != 512 or bpb[54:62] != b"FAT16   " or not total_secs
            or total_secs * sector > boot_bytes
            or boot_bytes - total_secs * sector >= sector * spc):
        raise ValueError("Unexpected FAT16 BPB geometry")
    fs_bytes = total_secs * sector
    cluster_size = sector * spc
    fat_bytes = fat_secs * sector
    fat_start = boot_origin + reserved * sector
    stream.seek(fat_start)
    fat0 = stream.read(fat_bytes)
    for _ in range(num_fats - 1):
        if stream.read(fat_bytes) != fat0:
            raise ValueError("Input FAT16 mirrors do not match")
    table = list(struct.unpack(f"<{fat_bytes // 2}H", fat0))
    root_start = fat_start + num_fats * fat_bytes
    root_bytes = root_entries * 32
    stream.seek(root_start)
    root_buf = bytearray(stream.read(root_bytes))
    data_start = root_start + root_bytes
    total_clusters = (boot_origin + fs_bytes - data_start) // cluster_size
    max_cluster = min(len(table), 2 + total_clusters)

    root_map = {}
    lfn = []
    for pos in range(0, root_bytes, 32):
        row = root_buf[pos:pos + 32]
        if row[0] == 0:
            break
        if row[0] == 0xE5:
            lfn.clear()
            continue
        if row[11] == 0x0F:
            lfn.insert(0, bytes(row[1:11] + row[14:26] + row[28:32]))
            continue
        short = bytes(row[:8]).decode("ascii", "replace").strip()
        ext = bytes(row[8:11]).decode("ascii", "replace").strip()
        name = (
            b"".join(lfn).decode("utf-16le").split("\0")[0].rstrip("\uffff")
            if lfn else short + ("." + ext if ext else "")
        )
        lfn.clear()
        if row[11] & 0x18:
            continue
        start_c, fsize = struct.unpack_from("<HI", row, 26)
        root_map[name.lower()] = (pos, start_c, fsize)

    for target_name, payload in updates.items():
        if target_name not in root_map:
            raise ValueError(f"Root SFN entry missing for {target_name}")
        pos, old_start, _ = root_map[target_name]
        cur = old_start
        seen = set()
        while 2 <= cur < 0xFFF8:
            if cur in seen or cur >= max_cluster:
                raise ValueError(f"Corrupt cluster chain on {target_name}")
            seen.add(cur)
            nxt = table[cur]
            table[cur] = 0
            stream.seek(data_start + (cur - 2) * cluster_size)
            stream.write(b"\x00" * cluster_size)
            cur = nxt

        needed = max(1, (len(payload) + cluster_size - 1) // cluster_size) if payload else 0
        chain = []
        if needed:
            # Prefer allocating contiguously from old_start first when free
            if 2 <= old_start < max_cluster:
                c = old_start
                while c < max_cluster and len(chain) < needed and table[c] == 0:
                    chain.append(c)
                    c += 1
                if len(chain) < needed:
                    chain.clear()
            if not chain:
                for c in range(2, max_cluster):
                    if table[c] == 0:
                        chain.append(c)
                        if len(chain) == needed:
                            break
            if len(chain) != needed:
                raise ValueError(f"Insufficient free FAT16 space for {target_name}")
            for idx in range(len(chain) - 1):
                table[chain[idx]] = chain[idx + 1]
            table[chain[-1]] = 0xFFFF
            padded = payload + b"\x00" * (needed * cluster_size - len(payload))
            for idx, c in enumerate(chain):
                stream.seek(data_start + (c - 2) * cluster_size)
                stream.write(padded[idx * cluster_size:(idx + 1) * cluster_size])
            new_start = chain[0]
        else:
            new_start = 0
        struct.pack_into("<HI", root_buf, pos + 26, new_start, len(payload))

    packed_fat = struct.pack(f"<{len(table)}H", *table)
    stream.seek(fat_start)
    for _ in range(num_fats):
        stream.write(packed_fat)
    stream.seek(root_start)
    stream.write(root_buf)
    stream.flush()

    after_fat = Fat(stream, boot_origin)
    if set(after_fat.files) != set(before_hashes):
        raise ValueError("FAT16 file list changed unexpectedly")
    for name, old_digest in before_hashes.items():
        actual_bytes = after_fat.read(name)
        if name in updates:
            if actual_bytes != updates[name]:
                raise ValueError(f"FAT16 readback mismatch on updated file {name}")
        elif digest(actual_bytes) != old_digest:
            raise ValueError(f"FAT16 untouched file {name} changed digest!")
    return {k: digest(v) for k, v in updates.items()}


def build(base, output, replacements, boot_replacements=None):
    sidecar = Path(str(output) + ".sha256")
    if output.exists() or sidecar.exists() or (not replacements and not boot_replacements):
        raise ValueError("Supply a new candidate filename and at least one replacement")
    expected, base_name = Path(str(base) + ".sha256").read_text(encoding="utf-8-sig").split()
    if base_name.lstrip("*") != base.name or expected.lower() != file_hash(base):
        raise ValueError("Base image checksum mismatch")
    boot_changes = {}
    for name, source in (boot_replacements or ()):
        key = name.strip("/").lower()
        if key in boot_changes or key not in ALLOWED_BOOT_FILES:
            raise ValueError(f"Duplicate or unsupported boot file: {name}")
        boot_changes[key] = Path(source).read_bytes()
    changes = {}
    for name, source in (replacements or ()):
        validate_name(name)
        if name in changes or name in MANIFESTS:
            raise ValueError(f"Duplicate or managed file: {name}")
        content = Path(source).read_bytes()
        changes[name] = content.replace(b"\r\n", b"\n") if name.endswith((".py",".sh",".json",".html",".js")) else content
    with tempfile.TemporaryDirectory() as scratch, tempfile.TemporaryDirectory(
            dir=output.parent, prefix=".nac-img-") as publish:
        work = Path(scratch)
        ext = work / "storage.ext4"
        staged = Path(publish) / output.name
        with base.open("rb") as src:
            offset = storage_offset(src)
            src.seek(offset)
            with ext.open("wb") as dest:
                shutil.copyfileobj(src, dest, 4 << 20)
        tracked = set()
        for manifest in MANIFESTS:
            rows = manifest_entries(ext, manifest)
            tracked.update(path for _, _, path in rows)
            if any(path in changes for _, _, path in rows):
                changes[manifest] = "".join(
                    f"{digest(changes[path]) if path in changes else old}  {name}\n"
                    for old, name, path in rows).encode("ascii")
        if any(name not in tracked and name not in MANIFESTS for name in changes):
            raise ValueError("This builder updates only existing manifest-tracked files")
        commands = []
        modes = {name: metadata(ext, name) for name in changes}
        for i, (name, content) in enumerate(changes.items()):
            local = work / f"payload-{i}"
            local.write_bytes(content)
            target = f"{RELEASE}/{name}"
            commands += [f"rm {target}", f'write "{local}" {target}',
                         f"set_inode_field {target} mode {modes[name]}"]
        result = subprocess.run(["debugfs", "-w", "-f", "-", ext], input="\n".join(commands)+"\n",
                                text=True, capture_output=True, check=True)
        if any(line and not line.startswith("debugfs ") for line in result.stderr.splitlines()):
            raise ValueError(result.stderr)
        subprocess.run(["e2fsck", "-fn", ext], check=True)
        prefix_hash = hashlib.sha256()
        with base.open("rb") as src, staged.open("w+b") as dest:
            boot_origin, boot_bytes = boot_partition_bounds(src)
            if boot_origin + boot_bytes > offset:
                raise ValueError("Boot partition overlaps STORAGE")
            src.seek(0)
            remaining = offset
            while remaining:
                data = src.read(min(4 << 20, remaining))
                if not data:
                    raise EOFError("Truncated boot area")
                dest.write(data)
                if not boot_changes:
                    prefix_hash.update(data)
                remaining -= len(data)
            if boot_changes:
                update_fat16_boot_files(dest, boot_origin, boot_bytes, boot_changes)
                dest.seek(0)
                for rem in range(0, offset, 4 << 20):
                    prefix_hash.update(dest.read(min(4 << 20, offset - rem)))
                dest.seek(offset)
            with ext.open("rb") as storage:
                shutil.copyfileobj(storage, dest, 4 << 20)
        with staged.open("rb") as src:
            if staged.stat().st_size != base.stat().st_size or storage_offset(src) != offset:
                raise ValueError("Candidate disk layout changed")
            src.seek(0)
            actual = hashlib.sha256()
            for remaining in range(0, offset, 4 << 20):
                actual.update(src.read(min(4 << 20, offset - remaining)))
            if actual.digest() != prefix_hash.digest():
                raise ValueError("Boot area mismatch")
        fs = f"{staged}?offset={offset}"
        hashes = {}
        for manifest in MANIFESTS:
            for expected_hash, _, path in manifest_entries(fs, manifest):
                if path not in hashes:
                    hashes[path] = digest(read_ext(fs, f"cat {RELEASE}/{path}"))
                if hashes[path] != expected_hash:
                    raise ValueError(f"Candidate manifest mismatch: {manifest} -> {path}")
        for name, content in changes.items():
            if read_ext(fs, f"cat {RELEASE}/{name}") != content or metadata(fs, name) != modes[name]:
                raise ValueError(f"Candidate readback mismatch: {name}")
        checksum = file_hash(staged)
        staged_sha = Path(publish) / sidecar.name
        staged_sha.write_text(f"{checksum}  {output.name}\n", encoding="ascii")
        os.link(staged, output)
        try:
            os.link(staged_sha, sidecar)
        except OSError:
            output.unlink()
            raise
        print(f"{output.name}: {checksum}; {len(hashes)} release entries verified", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--replace", nargs=2, action="append", default=[],
                        metavar=("RELEASE_PATH", "LOCAL_FILE"))
    parser.add_argument("--replace-boot", nargs=2, action="append", default=[],
                        metavar=("BOOT_FILE", "LOCAL_FILE"))
    args = parser.parse_args()
    if not args.replace and not args.replace_boot:
        parser.error("at least one --replace or --replace-boot is required")
    build(args.base.resolve(), args.output.resolve(), args.replace, args.replace_boot)

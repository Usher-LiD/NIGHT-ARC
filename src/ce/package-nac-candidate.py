"""Build a Rufus candidate from a clean NAC IMG with small application updates."""
import argparse
import hashlib
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
from pathlib import Path


RELEASE = "/nac-file-owner/a1h-cec-20261206"
# Children must precede the manifests that record their hashes.
MANIFESTS = ("lan-console/web.sha256", "shader-cache.sha256", "candidate-player.sha256",
             "foreground.sha256", "development.sha256")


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


def build(base, output, replacements):
    sidecar = Path(str(output) + ".sha256")
    if output.exists() or sidecar.exists() or not replacements:
        raise ValueError("Supply a new candidate filename and at least one replacement")
    expected, base_name = Path(str(base) + ".sha256").read_text(encoding="utf-8-sig").split()
    if base_name.lstrip("*") != base.name or expected.lower() != file_hash(base):
        raise ValueError("Base image checksum mismatch")
    changes = {}
    for name, source in replacements:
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
        with base.open("rb") as src, staged.open("xb") as dest:
            remaining = offset
            while remaining:
                data = src.read(min(4 << 20, remaining))
                if not data:
                    raise EOFError("Truncated boot area")
                dest.write(data)
                prefix_hash.update(data)
                remaining -= len(data)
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
    parser.add_argument("--replace", nargs=2, action="append", metavar=("RELEASE_PATH", "LOCAL_FILE"),
                        required=True)
    args = parser.parse_args()
    build(args.base.resolve(), args.output.resolve(), args.replace)

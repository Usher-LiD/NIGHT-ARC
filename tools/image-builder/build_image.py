"""Assemble one local Candidate-03 image using authenticated upstream downloads."""
import argparse
import contextlib
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

import compression.zstd as zstd

# The Windows embedded interpreter uses an isolated import path.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from formats import BOOT, STORAGE, DISK_BYTES, Fat, check, file_hash, kernel_sections

DONOR_URL = ("https://github.com/CoreELEC/CoreELEC/releases/download/22.0-Piers_rc1/"
             "CoreELEC-Amlogic-no.aarch64-22.0-Piers_rc1-Generic.img.gz")
DONOR_GZ = "21fc51990355adfb0f8e98df4dbd278cbb554ba346cba8e8f7c60bc4188a3eca"
DONOR_RAW = "19c62cd590987bd322e95f5dd5df1517722fa702b4bbb6f329130dfb3563da78"
DONOR_PSEUDO = "93ddbd35ef2a8c08e96ca615c86b8a2428eeccf68988dd690abe6430f35acdd6"
NUMPY_URL = ("https://files.pythonhosted.org/packages/d5/91/64288395ee1799bd2e0b04a305dce9666da90c961e1f3fe982a05ee1c036/"
             "numpy-2.4.6-cp314-cp314-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl")
NUMPY_HASH = "40fdc1ae7125e518ea98e53e69a4ebc27e1fd50510c47b7ea130cf21e5e1d42b"
ZSTD_URL = "https://github.com/meta/zstd/releases/download/v1.5.5/zstd-v1.5.5-win64.zip"
ZSTD_HASH = "1ab47163dd8ea8c3ef35311ba77808870347e2f0e3e50acd4e99a21c0d87da2c"
OUTPUT = "NIGHT-ARC-Candidate-03-public-no-dovi.img"


def download(cache, url, expected):
    path = cache / url.rsplit("/", 1)[1]
    if path.is_file() and file_hash(path) == expected:
        return path
    print("Downloading", path.name, flush=True)
    # A partial download is never accepted as a cached package.
    with tempfile.NamedTemporaryFile(dir=cache, delete=False) as temp:
        staged = Path(temp.name)
    try:
        curl = Path(os.environ["SystemRoot"]) / "System32/curl.exe"
        subprocess.run([curl, "--fail", "--location", "--show-error", "--silent",
                        "--retry", "2", "--proto", "=https", "--proto-redir", "=https",
                        "--output", staged, url], check=True)
        check(file_hash(staged), expected, path.name)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    return path


def prepare_tools(cache, work):
    tools = work / "tools"
    tools.mkdir()
    for item in json.loads((HERE/"tools.json").read_text()):
        archive = download(cache, item["url"], item["sha256"])
        with tarfile.open(archive) as tar:
            for member in item["members"]:
                with tar.extractfile(member) as src, (tools/Path(member).name).open("xb") as out:
                    shutil.copyfileobj(src, out)
    with zipfile.ZipFile(download(cache, ZSTD_URL, ZSTD_HASH)) as z:
        (tools/"zstd.exe").write_bytes(z.read("zstd-v1.5.5-win64/zstd.exe"))
    return tools


def copy_range(source, output, length):
    while length:
        chunk = source.read(min(length, 1<<20))
        if not chunk:
            raise ValueError("Source range ends early")
        output.write(chunk)
        length -= len(chunk)


class Assembler:
    def __init__(self, work, recipe, payload, fat, wheel):
        self.work, self.recipe = work, recipe
        self.payload, self.fat, self.wheel = payload, fat, wheel

    def write(self, key, dest, base=0):
        from io import BytesIO
        length = self.recipe["sizes"][key]
        dest.truncate(base+length)
        last = 0
        with contextlib.ExitStack() as stack:
            opened = {}
            for pos, size, (kind, name), start in self.recipe["parts"][key]:
                if size <= 0 or start < 0 or last > pos or pos + size > length:
                    raise ValueError("Invalid recipe range: " + key)
                last = pos+size
                if kind == "file":
                    if name not in opened:
                        opened[name] = stack.enter_context((self.work/name).open("rb"))
                    src = opened[name]
                elif kind == "blob":
                    src = BytesIO(self.payload.read(name))
                elif kind == "fat":
                    src = BytesIO(self.fat.read(name))
                elif kind == "wheel":
                    src = BytesIO(self.wheel.read(name))
                else:
                    raise ValueError("Unknown source: " + kind)
                src.seek(start)
                dest.seek(base+pos)
                copy_range(src,dest,size)


def build(output_dir):
    output_dir.mkdir(exist_ok=True, parents=True)
    output = output_dir / OUTPUT
    pins=json.loads((HERE/"release.json").read_text())
    if output.exists():
        check(file_hash(output),pins["image"],"Existing file (move it aside if different)")
        print("Already verified:", output, flush=True)
        return
    if shutil.disk_usage(output_dir).free < 7*1024**3:
        raise ValueError("Allow at least 7 GiB of free space in the output directory.")
    payload = HERE/"candidate-03-data.zip"
    check(file_hash(payload), pins["payload"], "project data ZIP")
    cache = output_dir / "downloads"
    cache.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".nac-build-", dir=output_dir) as tmp, contextlib.ExitStack() as stack:
        work = Path(tmp)
        donor = download(cache,DONOR_URL,DONOR_GZ)
        print("Verifying official disk and reconstructing SYSTEM...",flush=True)
        with gzip.open(donor,"rb") as src, (work/"coreelec.img").open("xb") as out:
            shutil.copyfileobj(src,out,4<<20)
        check(file_hash(work/"coreelec.img"),DONOR_RAW,"official disk")
        fat = Fat(stack.enter_context((work/"coreelec.img").open("rb")),BOOT)
        (work/"donor.sq").write_bytes(fat.read("system"))
        kernel = fat.read("kernel.img")
        start, length = kernel_sections(kernel)[1]
        (work/"donor.cpio").write_bytes(zstd.decompress(kernel[start:start+length]))
        tools = prepare_tools(cache, work)
        def run(exe, *args):
            subprocess.run([tools/exe,*args], cwd=work, check=True,
                           stdout=subprocess.DEVNULL)
        run("unsquashfs.exe","-no-progress","-pf","donor.pseudo","donor.sq")
        check(file_hash(work/"donor.pseudo"),DONOR_PSEUDO,"donor filesystem layout")
        data=stack.enter_context(zipfile.ZipFile(payload))
        recipe=json.loads(data.read("recipe.json"))
        check(recipe["public_sha256"],pins["image"],"public recipe")
        wheel=stack.enter_context(zipfile.ZipFile(download(cache,NUMPY_URL,NUMPY_HASH)))
        assembler=Assembler(work,recipe,data,fat,wheel)
        for key, name in (("pseudo","target.pseudo"),("cpio","target.cpio")):
            with (work/name).open("xb") as f:
                assembler.write(key,f)
        (work/"empty").mkdir()
        run("mksquashfs.exe","empty","SYSTEM","-pf","target.pseudo","-noappend","-no-progress",
            "-comp","lzo","-b","524288","-no-xattrs","-processors","4","-root-time","1791062023",
            "-root-mode","775","-root-uid","0","-root-gid","0","-mkfs-time","1796523096")
        check(file_hash(work/"SYSTEM"),recipe["system_sha256"],"Candidate-03 SYSTEM")
        run("zstd.exe","-q","-3","target.cpio","-o","ramdisk.zst")
        with (work/"kernel.img").open("xb") as f:
            assembler.write("kernel",f)
        check(file_hash(work/"kernel.img"),recipe["kernel_sha256"],"Candidate-03 kernel")
        print("Assembling boot and storage partitions...",flush=True)
        staged = work/"verified.img"
        with staged.open("xb") as f:
            assembler.write("flash",f)
            assembler.write("storage",f,STORAGE)
        check(staged.stat().st_size,DISK_BYTES,"public image length")
        check(file_hash(staged),pins["image"],"public image SHA-256")
        # Windows rename is atomic and fails if another process already produced the target.
        staged.rename(output)
    print("Verified SHA-256:",pins["image"],"\nRufus image:",output,flush=True)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=HERE/"output")
    try:
        build(parser.parse_args().output_dir.resolve())
    except (OSError, ValueError, subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        sys.exit(f"Build failed: {error}")


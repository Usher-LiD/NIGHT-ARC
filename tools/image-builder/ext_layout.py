"""Maintainer helper. Export allocated ext4 extents using e2fsprogs, read-only."""
import argparse
import json
import re
import subprocess
from pathlib import Path


def read_extents(image, destination):
    def debug(*args, commands=None):
        return subprocess.run(["debugfs",*args,str(image)],input=commands,
                              capture_output=True,text=True,check=True).stdout
    names = {}
    directories = {2}
    pending = ["/"]
    while pending:
        root = pending.pop()
        for line in debug("-R", "ls -p " + root).splitlines():
            if not line.startswith("/"):
                continue
            _, inode, mode, uid, gid, name, size, _ = line.split("/")
            if not int(inode) or name in (".",".."):
                continue
            path = root.rstrip("/") + "/" + name
            if mode.startswith("04"):
                directories.add(int(inode))
                pending.append(path)
            elif mode.startswith("10"):
                names[int(inode)] = (path,int(size))
    inodes = sorted(set(names) | directories | {8})
    commands = "".join(f"stat <{ino}>\n" for ino in inodes)
    listing = debug("-f","/dev/stdin",commands=commands)
    metadata = [[int(block),1] for block in debug("-R","blocks <7>").split()]
    desc = {}
    for record in listing.split("debugfs: stat <")[1:]:
        inode = int(record.split(">")[0])
        tree = record.partition("EXTENTS:")[2]
        runs = [[int(lo),int(block),int(hi or lo)-int(lo)+1] for lo,hi,block
                in re.findall(r"\((\d+)(?:-(\d+))?\):(\d+)",tree)]
        metadata.extend([int(b),1] for b in re.findall(r"\(ETB\d+\):(\d+)",tree))
        if inode in names:
            path,size = names[inode]
            desc[path] = {"size":size, "runs":runs}
        else:
            metadata.extend([block,length] for _,block,length in runs)
    if len(desc) != len(names) or len(desc) != 995:
        raise ValueError("Unexpected Candidate-03 file inventory")
    (destination/"extents.json").write_text(json.dumps(desc))
    (destination/"ext-metadata-blocks.json").write_text(json.dumps(metadata))


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("partition",type=Path)
    parser.add_argument("directory",type=Path)
    args=parser.parse_args()
    read_extents(args.partition,args.directory)


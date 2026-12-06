"""Adapt the validated external-FD GPU reader for one draw and a live return."""
from pathlib import Path
import sys

source = Path(sys.argv[1]).read_text()
anchor = '                completion = "sync_file"'
if source.count(anchor) != 1 or source.count("CHECK_QUADRANTS = True") != 1:
    raise ValueError("Expected the external-FD live reader")
source = source.replace("CHECK_QUADRANTS = True", "CHECK_QUADRANTS = False")
source = source.replace(anchor, anchor + """
                token = tuple(map(int, os.environ["NIGHT_ARC_FRAME"].split(",")))
                ctl = int(os.environ["NIGHT_ARC_CTL"])
                fcntl.ioctl(ctl, 0x40204c76, struct.pack("=4Q", *token, fd))
                result["returned"] = True""")
Path(sys.argv[2]).write_text(source)

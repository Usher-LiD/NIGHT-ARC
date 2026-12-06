"""Verify the offsets used in the rotation probes against this candidate object."""
import re
import subprocess
import sys

obj = sys.argv[1]
expected = {"vdin_dev_s": {"index":5816, "work_mode":6924, "game_mode":6588,
            "afbce_mode":6640, "afbce_valid":6644, "double_wr":6791,
            "canvas_w":6220, "canvas_h":6216, "source_bitdepth":5728,
            "full_pack":6568, "frame_cnt":6820},
            "vf_entry": {"vf":0}, "vframe_s":{"index":0}}
dump = subprocess.check_output(["readelf","--debug-dump=info",obj],text=True)
seen = {}
stack = []
for line in dump.splitlines():
    tag = re.match(r"\s*<(\d+)><[0-9a-f]+>: Abbrev Number: \d+(?: \((DW_TAG_\w+)\))?",line)
    if tag:
        level = int(tag[1])
        stack = stack[:level] + [{"tag":tag[2]}]
        continue
    if not stack:
        continue
    if "DW_AT_name " in line:
        stack[-1]["name"] = line.rsplit(":", 1)[-1].strip()
    elif "DW_AT_data_member_location:" in line and len(stack) >= 2:
        parent, member = stack[-2:]
        name, field = parent.get("name"), member.get("name")
        if parent["tag"] == "DW_TAG_structure_type" and field in expected.get(name,{}):
            value = int(line.rsplit(":",1)[1].strip(),0)
            if value != expected[name][field]:
                raise ValueError((name,field,value))
            seen.setdefault(name,{})[field] = value
if seen != expected:
    raise ValueError(f"Incomplete offset coverage: {seen}")
print("PASS: 13 candidate DWARF member offsets match the rotation probes")

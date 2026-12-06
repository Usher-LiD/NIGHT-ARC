"""Cross-check a bounded T7 4K24 moving-reference trial from its saved traces."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import re
import struct
import sys
import tarfile


def require(ok, message):
    if not ok:
        raise ValueError(message)


def verify(archive):
    with tarfile.open(archive) as tar:
        return verify_records(lambda name: tar.extractfile(name).read(), 2160, reference=True)


def verify_records(read, count, *, reference, expect_qualified=False):
    pool = read("pool").decode()
    epoch = int(read("epoch"))
    frames = list(map(json.loads, read("frames.jsonl").splitlines()))
    history = read("history").decode().splitlines()
    trace = read("slot-trace.txt").decode()
    irq_name = read("slot-trace-ready").decode().strip()
    summary = json.loads(read("bus-summary"))
    bus = read("bus.bin")
    record = struct.Struct("<QQ11I")
    require(len(frames) == count, f"Incomplete {count}-frame trial")
    require(f"active=1 epoch={epoch} slots=10 " in pool, "Wrong pool")
    addresses = {int(i): int(a,16) for i,e,a in re.findall(
        r"slot=(\d+) alloc=\d+ epoch=(\d+) gen=\d+ paddr=(0x[0-9a-f]+)", pool) if int(e)==epoch}
    require(len(set(addresses.values())) == len(addresses) == 10, "Slot address collision")
    indexed = {f["seq"]:f for f in frames}
    seqs = [f["seq"] for f in frames]
    require(seqs == sorted(indexed), "Repeated or unordered capture")
    if reference:
        flips = csv.DictReader(read("flips.csv").decode().splitlines())
        require(seqs == [int(f["capture_seq"]) for f in flips], "Capture/flip mismatch")
    records = defaultdict(list)
    raw = {}
    producer = None
    for line in history:
        prefix, _, msg = line.partition(";")
        tag, _, tail = msg.partition(" ")
        namespace, sep, event = tag.partition("_")
        require(sep and namespace.isalnum() and producer in (None, namespace),
                "Invalid or mixed history producer")
        producer = namespace
        fields = {k:int(v,0) for k,v in re.findall(r"(\w+)=(0x[0-9a-f]+|\d+)",tail)}
        require(fields.get("epoch") == epoch, "Unexpected event epoch")
        if event == "stream_rewrite":
            old = fields["old"]
            require(old not in raw and old in indexed and fields["new"] > old, "Invalid raw witness")
            require(fields["base"]*16 == addresses[fields["slot"]]
                    and fields["slot"] == indexed[old]["slot"], "Wrong raw address")
            raw[old] = fields["new"]
        else:
            require(event != "burst_write_while_held", "Writer touched a held slot")
            records[fields["slot"],fields["seq"]].append((event,int(prefix.split(",")[1]),fields))
    require(set(records)=={(f["slot"],f["seq"]) for f in frames}, "Unaccounted lease")
    written, total = map(int, re.search(r"entries-in-buffer/entries-written:\s*(\d+)/(\d+)",trace).groups())
    require(written == total and written>0, "Overwritten trace")
    edges, pubs, requests, puts = [], [], defaultdict(list), defaultdict(list)
    checked = defaultdict(list)
    found_irq = None
    for sec, frac, event, detail in re.findall(r"(\d+)\.(\d+): (irq_handler_entry|request|publish|put|qualified): ([^\n]+)",trace):
        stamp = int(sec)*10**9+int(frac.ljust(9,"0"))
        if event == "qualified":
            require('stage="irq_checked"' in detail, "Unexpected completion stage")
            dev = re.search(r"dev=(0x[0-9a-f]+)",detail).group(1)
            checked[dev].append(stamp)
            continue
        if event == "irq_handler_entry":
            irq = re.fullmatch(r"(irq=\d+) name=vdin0_wr_done",detail.strip())
            require(irq and irq_name in (irq[1], "name=vdin0_wr_done")
                    and found_irq in (None,irq[1]), "Unexpected or changed IRQ")
            found_irq = irq[1]
            edges.append(stamp)
            continue
        slot, desc = re.search(r"slot=(\d+) desc=(0x[0-9a-f]+)",detail).groups()
        key = int(slot),desc
        if event == "publish":
            pubs.append((stamp,key))
        elif event == "request":
            dev = re.search(r"dev=(0x[0-9a-f]+)",detail)
            requests[key].append((stamp, detail.rstrip().endswith(" rdma=1"), dev.group(1) if dev else ""))
        else:
            puts[key].append(stamp)
    require(sum(map(len,checked.values()))+len(edges)+len(pubs)+sum(map(len,requests.values()))+sum(map(len,puts.values())) == written,
            "Incomplete event parse")
    require(checked or not expect_qualified, "Qualified write-completion probe returned no events")
    pub_times = [p[0] for p in pubs]
    by_key = defaultdict(list)
    for stamp,key in pubs:
        by_key[key].append(stamp)
    require(edges == sorted(set(edges)) and pub_times == sorted(pub_times), "Invalid trace clock")
    irq_index = bisect_right(edges, frames[0]["irq_ns"]+1000)-1
    offset = seqs[0]-irq_index
    require(summary["trace_fields"] == ["local","l2","async","gate","reset","request","base16",
                                        "chroma16","rdma","rdma_fifo","input"]
            and len(bus) == summary["samples"]*record.size and summary["invalid"] == 0, "Invalid T7 trace")
    bus_times = []
    last = -1
    for start, stop, *_ in record.iter_unpack(bus):
        require(last<start<=stop, "Invalid bus clock")
        bus_times.append(start)
        last = stop
    discrepancies, pixel_confirmed, native_only = [], 0, []
    min_samples, max_gap = len(bus_times), 0
    for f in frames:
        seq, slot = f["seq"], f["slot"]
        life = records[slot,seq]
        require(len(life)==5 and life[0][0]=="burst_hold" and life[0][2]["irq_ns"]==f["irq_ns"]
                and {l[0] for l in life[1:3]}=={"queue_display","queue_gpu"}
                and [l[0] for l in life[3:]]==["burst_return","burst_reuse"]
                and all(b[1]>a[1] for a,b in zip(life,life[1:])), f"Invalid lease {seq}")
        require(0<=seq-offset<len(edges), f"Unbracketed IRQ {seq}")
        edge = edges[seq-offset]
        require(-1000<=f["irq_ns"]-edge<=2_000_000, f"Ambiguous capture IRQ {seq}")
        near = pubs[bisect_left(pub_times,edge-2_000_000):bisect_right(pub_times,edge+2_000_000)]
        require(len(near)==1 and near[0][1][0]==slot, f"Invalid original publication {seq}")
        old_pub, key = near[0]
        next_pos = bisect_right(by_key[key],old_pub)
        require(next_pos < len(by_key[key]), f"Missing successor publication {seq}")
        next_pub = by_key[key][next_pos]
        j = bisect_left(edges,next_pub-2_000_000)
        require(bisect_right(edges,next_pub+2_000_000)==j+1, f"Ambiguous successor IRQ {seq}")
        new, end = offset+j,edges[j]
        require(len(pubs[bisect_left(pub_times,end-2_000_000):bisect_right(pub_times,end+2_000_000)])==1,
                f"Ambiguous successor publication {seq}")
        # A subsequent request for the same descriptor supersedes the old request.
        reqs = requests[key]
        k = bisect_left(reqs,(next_pub,False))-1
        require(k >= 0, f"Missing write request {seq}")
        req, rdma, dev = reqs[k]
        require(rdma and 70_000_000<=next_pub-req<=100_000_000
                and f["fence_ns"]<=f["return_ns"]<req, f"Invalid successor request {seq}")
        require(bisect_left(puts[key],req)-bisect_right(puts[key],old_pub)==1,
                f"Missing display release {seq}")
        # Check the middle of the write interval, with measured coverage at both ends.
        lo, hi = end-34_000_000, end-8_000_000
        start = bisect_left(bus_times,lo)*record.size
        stop = bisect_left(bus_times,hi)*record.size
        window = [r for r in record.iter_unpack(bus[start:stop]) if r[1]<=hi]
        require(window and req<lo and new>seq and all(r[0]<=r[1] and r[1]-r[0]<1_000_000
                and r[8]*16==addresses[slot] and r[7] & (1<<8) for r in window),
                f"Missing independent write address {seq}")
        gaps = [window[0][0]-lo, hi-window[-1][1]]+[b[0]-a[1] for a,b in zip(window,window[1:])]
        require(len(window)>=8 and max(gaps)<=4_000_000, f"Insufficient bus coverage {seq}")
        min_samples = min(min_samples,len(window))
        max_gap = max(max_gap,max(gaps))
        if checked:
            stamps = checked.get(dev, ())
            require(bisect_right(stamps,end+2_000_000)-bisect_left(stamps,end)==1,
                    f"Missing status-qualified IRQ {seq}")
        if new in indexed:
            nxt = indexed[new]
            require(nxt["slot"]==slot and life[-1][1]<records[slot,new][0][1], f"Wrong successor lease {seq}")
            if reference:
                require(all(isinstance(i,int) and 0<=i<192 for i in (f["ref"],nxt["ref"]))
                        and (nxt["ref"]-f["ref"])%192==(new-seq)%192!=0, f"Wrong new pixels {seq}")
                pixel_confirmed += 1
        else:
            require(checked or raw.get(seq)==new, f"No status-qualified witness for unread successor {seq}")
            native_only.append([seq,new])
        if raw.get(seq) != new:
            discrepancies.append(dict(old=seq,slot=slot,published=new,raw=raw.get(seq)))
    return dict(frames=len(frames), raw_records=len(raw), corroborated=len(frames),
                status_probe=bool(checked),
                irq=found_irq,
                new_pixels=pixel_confirmed, successor_without_gpu_read=native_only,
                min_register_samples=min_samples, max_sample_gap_ms=round(max_gap/1e6,4),
                legacy_counts=dict(Counter("missing" if s["raw"] is None else "wrong_irq"
                                           for s in discrepancies)), legacy_discrepancies=discrepancies,
                capture_gaps=[(a,b) for a,b in zip(seqs,seqs[1:]) if b!=a+1])


if __name__ == "__main__":
    print(json.dumps(verify(Path(sys.argv[1])),indent=2))

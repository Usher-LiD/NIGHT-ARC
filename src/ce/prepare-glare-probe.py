"""Instrument a private copy of the deployed reader, after its GPU fence."""
from pathlib import Path

reader=Path("foreground-reader.py")
s=reader.read_text()
anchor="        try: yield acquire,ch.sendall"
insert='''        memories=[stack.enter_context(mmap.mmap(fd,pitch*height,access=mmap.ACCESS_READ))
                  for _,fd,pitch,height in targets]
        def sample_output(slot):
            _,fd,pitch,_=targets[slot]
            points=((2220,1822),(2220,1908),(1300,1780),(1200,2010))
            fcntl.ioctl(fd,0x40086200,struct.pack("=Q",1))
            try:
                words=[struct.unpack_from("<I",memories[slot],y*pitch+x*4)[0] for x,y in points]
            finally:
                fcntl.ioctl(fd,0x40086200,struct.pack("=Q",5))
            return [[(word>>shift)&1023 for shift in (0,10,20)] for word in words]
        mapping.sample_output=sample_output
'''
assert s.count(anchor)==1
s=s.replace(anchor,insert+anchor)
anchor="                        map_timing['ready_send_start_ns']=clock()"
assert s.count(anchor)==1
s=s.replace(anchor,'''                        if seq%12==0:
                            map_timing["glare_rgb10"]=mapping.sample_output(grant[0])
                            map_timing["subtitle_enabled"]=mapping.frame_policy.enabled
                            map_timing["policy_applied"]=bool(mapping.has_fill)
'''+anchor)
reader.write_text(s)

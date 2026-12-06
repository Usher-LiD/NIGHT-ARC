"""Temporary on-device crossover measurement of the live LLDV renderer."""
import time
from pathlib import Path


class MovieStages:
    # Mirror the order for the second half. Each input exercises every case.
    conditions=((False,True),(False,False),(True,False),(True,True),
                (True,True),(True,False),(False,False),(False,True))

    def __init__(self,m,stack,frames):
        from ui_status import panel_visible,set_panel_visible
        if frames%8 or frames//8<48:
            raise ValueError("Expected eight equal playback measurement blocks")
        self.size=frames//8
        self.panel=Path("/run/night-arc-panel.json")
        self.show=set_panel_visible
        stack.callback(self.show,panel_visible(self.panel),self.panel)
        self.block=-1
        self.fast=False
        self.probe=False
        self.marks={}
        self.m=m
        self.original=m.stage_mark
        m.stage_mark=self.mark
        stack.callback(setattr,m,"stage_mark",self.original)

    def begin(self,n):
        block=min(n//self.size,7)
        self.fast,visible=self.conditions[block]
        if block!=self.block:
            self.show(visible,self.panel)
            self.block=block
            print("NAC_LL422_STAGE_BLOCK",block,"words",self.fast,"visible",visible,flush=True)
        phase=n%self.size
        self.probe=n<8*self.size and phase>=24 and phase%8==0
        self.marks={}
        self.m.profile_pair=self.probe

    def mark(self,label):
        self.original(label)
        if self.probe:
            if label in ("volume_ready","pair_ready"):
                self.m.finish()
            self.marks[label]=time.monotonic_ns()

    def record(self,row):
        row.update(stage_block=self.block,stage_probe=self.probe,
                   panel_skipped=getattr(self.m,"panel_skipped",False))
        if self.probe:
            row["stage_ns"]=self.marks.copy()
            row["statistics"]=list(self.m.native_metadata)

"""Cache the foreground's actual premultiplied writes for the 4K candidate."""
import struct


X,Y,W,H=96,1416,2880,648
TW,TH=192,32
COLS=(W+TW-1)//TW
ROWS=(H+TH-1)//TH
VERSIONS=struct.Struct(f"={COLS*ROWS}Q")
PIXELS=4096
SIZE=PIXELS+4*W*H


class PanelWrites:
    def __init__(self,primary,pitch,shared):
        self.primary=primary
        self.pitch=pitch
        self.shared=shared
        self.dirty=set()

    def __setitem__(self,key,value):
        self.primary[key]=value
        row,col=divmod(key.start,self.pitch)
        row-=Y
        start=col-X*4
        end=start+len(value)
        if not (0<=row<H and 0<=start<end<=4*W and key.stop-key.start==len(value)):
            raise ValueError("Unexpected OSD write outside the 4K menu")
        pos=PIXELS+4*W*row+start
        data=bytes(value)
        old=self.shared[pos:pos+len(data)]
        if old==data:
            return
        self.shared[pos:pos+len(data)]=data
        for x in range(start//(4*TW),1+(end-1)//(4*TW)):
            tile=(row//TH)*COLS+x
            if tile not in self.dirty:
                a=max(0,x*TW*4-start)
                b=min(len(data),(x+1)*TW*4-start)
                if old[a:b]!=data[a:b]:
                    self.dirty.add(tile)

    def publish(self):
        for tile in self.dirty:
            off=24+8*tile
            version=struct.unpack_from("=Q",self.shared,off)[0]
            struct.pack_into("=Q",self.shared,off,version+1)


def rectangles(old,new):
    if old is None:
        return [(0,0,W,H)]
    result=[]
    for y in range(ROWS):
        columns=[x for x in range(COLS) if old[y*COLS+x]!=new[y*COLS+x]]
        if not columns:
            continue
        x=columns[0]*TW
        w=min(W,(columns[-1]+1)*TW)-x
        h=min(TH,H-y*TH)
        if result and result[-1][0]==x and result[-1][2]==w and result[-1][1]+result[-1][3]==y*TH:
            ox,oy,ow,oh=result[-1]
            result[-1]=(ox,oy,ow,oh+h)
        else:
            result.append((x,y*TH,w,h))
    return result

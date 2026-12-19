"""Find an AB30 overlay supporting the producer's layout below the owner's menu."""
import array
import fcntl
import os
import struct

AB30=int.from_bytes(b"AB30","little")

def query(fd,number,layout,*args):
    data=bytearray(struct.pack(layout,*args))
    fcntl.ioctl(fd,0xc0006400 | (len(data)<<16) | number,data,True)
    return struct.unpack(layout,data)

def vector(kind,count):
    return array.array(kind,[0])*count

def ab30_modifiers(fd,blob_id):
    if not blob_id: return set()
    _,size,_=query(fd,0xac,"=IIQ",blob_id,0,0)
    data=bytearray(size)
    import ctypes
    if size<24: return set()
    addr=ctypes.addressof(ctypes.c_char.from_buffer(data))
    query(fd,0xac,"=IIQ",blob_id,size,addr)
    _,_,nf,fo,nm,mo=struct.unpack_from("=6I",data)
    fmts=struct.unpack_from(f"={nf}I",data,fo)
    if AB30 not in fmts: return set()
    idx=fmts.index(AB30)
    layouts=set()
    for n in range(nm):
        bits,start,_,modifier=struct.unpack_from("=QIIQ",data,mo+24*n)
        if 0<=idx-start<64 and bits&(1<<(idx-start)): layouts.add(modifier)
    return layouts

def properties(fd,plane,kind=0xeeeeeeee):
    layout="=QQIII4x"
    count=query(fd,0xb9,layout,0,0,0,plane,kind)[2]
    ids,vals=vector("I",count),vector("Q",count)
    if query(fd,0xb9,layout,ids.buffer_info()[0],vals.buffer_info()[0],count,plane,kind)[2]!=count:
        raise RuntimeError("Plane properties changed")
    out={}
    for prop,value in zip(ids,vals):
        form="=QQII32sII"
        _,_,_,flags,raw,n,_=query(fd,0xaa,form,0,0,prop,0,b"",0,0)
        name=raw.partition(b"\0")[0].decode()
        bounds=()
        if name=="zpos" and flags&2 and n==2:
            limits=vector("Q",2)
            query(fd,0xaa,form,limits.buffer_info()[0],0,prop,0,b"",2,0)
            bounds=tuple(limits)
        out[name]=(prop,value,bounds)
    return out

def read_planes(fd):
    # Enable atomic properties only for the querying file description.
    fcntl.ioctl(fd,0x4010640d,struct.pack("=QQ",3,1))
    count=query(fd,0xb5,"=QI4x",0,0)[1]
    ids=vector("I",count)
    if query(fd,0xb5,"=QI4x",ids.buffer_info()[0],count)[1]!=count:
        raise RuntimeError("Plane list changed")
    planes=[]
    for ident in ids:
        _,crtc,fb,mask,*_=query(fd,0xb6,"=6IQ",ident,0,0,0,0,0,0)
        props=properties(fd,ident)
        layouts=ab30_modifiers(fd,props.get("IN_FORMATS",(0,0))[1])
        planes.append(dict(id=ident,crtc=crtc,fb=fb,mask=mask,props=props,
                           linear=0 in layouts,modifiers=layouts))
    return planes

def choose(planes,crtc,crtc_index,menu_fb,modifier=0):
    menu=next(p for p in planes if p["fb"]==menu_fb and menu_fb and p["crtc"]==crtc)
    menu_prop,old,limits=menu["props"]["zpos"]
    if not limits: raise RuntimeError("Unknown menu layer range")
    used={p["props"]["zpos"][1] for p in planes if p["crtc"]==crtc and p["fb"] and p!=menu}
    for p in planes:
        props=p["props"]
        if p["fb"] or p["crtc"] or not p["mask"]&(1<<crtc_index) or modifier not in p["modifiers"]: continue
        if props["type"][1]!=0 or props.get("meson.plane.occupied",(0,0))[1]: continue
        low,high=props["zpos"][2]
        for top in range(old,limits[1]+1):
            if top in used: continue
            for below in range(min(top-1,high),low-1,-1):
                if below not in used:
                    return (p["id"],{k:v[0] for k,v in props.items()},below,
                            (menu["id"],menu_prop,old,top))
    raise RuntimeError(f"No free AB30 layer for modifier {modifier:#x} below the menu")

def set_plane_property(fd, plane_id, prop_id, value):
    objects=array.array("I",[plane_id])
    counts=array.array("I",[1])
    ids=array.array("I",[prop_id])
    vals=array.array("Q",[int(value)])
    for flags in (0, 0x400):
        try:
            arg=struct.pack("=II6Q",flags,1,objects.buffer_info()[0],counts.buffer_info()[0],
                            ids.buffer_info()[0],vals.buffer_info()[0],0,0)
            fcntl.ioctl(fd,0xc03864bc,arg)
            return True
        except OSError:
            pass
    try:
        data=bytearray(struct.pack("=QIII4x",int(value),prop_id,plane_id,0xeeeeeeee))
        fcntl.ioctl(fd,0xc01864ba,data,True)
        return True
    except OSError:
        return False

def restore_primary_plane_opacity(fd=None, crtc=92):
    own_fd=False
    if fd is None:
        try:
            fd=os.open("/dev/dri/card0",os.O_RDWR|os.O_CLOEXEC)
        except OSError:
            return False
        own_fd=True
    try:
        if own_fd:
            try:
                fcntl.ioctl(fd,0x641e,0)  # DRM_IOCTL_SET_MASTER
            except OSError:
                pass
        try:
            fcntl.ioctl(fd,0x4010640d,struct.pack("=QQ",2,1))  # UNIVERSAL_PLANES
        except OSError:
            pass
        planes=read_planes(fd)
        restored=False
        for p in planes:
            props=p["props"]
            ptype=props.get("type",(0,99))[1]
            if ptype==1 and (p["crtc"]==crtc or (p["mask"]&1)):
                if "alpha" in props:
                    alpha_id,alpha_val,_=props["alpha"]
                    if alpha_val!=65535:
                        if set_plane_property(fd,p["id"],alpha_id,65535):
                            print(f"NIGHT_ARC_PRIMARY_ALPHA_RESTORED_PY plane={p['id']} prev={alpha_val}",flush=True)
                            restored=True
        return restored
    except (OSError,RuntimeError):
        return False
    finally:
        if own_fd:
            try:
                os.close(fd)
            except OSError:
                pass

if __name__=="__main__":
    import sys
    fd=os.open("/dev/dri/card0",os.O_RDONLY|os.O_CLOEXEC)
    try:
        planes=read_planes(fd)
        plane,_,below,menu=choose(planes,*map(int,sys.argv[1:]))
        print(f"mapped plane={plane} zpos={below}; menu plane={menu[0]} original={menu[2]} active={menu[3]}")
    finally: os.close(fd)

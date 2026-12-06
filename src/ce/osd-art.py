"""Rasterize the two status cards at 1080p logical size for the CE framebuffer."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
import sys

BRAND_NAME = "NIGHT ARC"

font_path, out = sys.argv[1:]
out = Path(out)
def font(size):
    return ImageFont.truetype(font_path, size)

def arc(draw, x, y, size, color):
    # Two tapered edges meet at the tips of a rising orbital arc.
    import math
    points = []
    for edge in (1, -1):
        steps = range(65) if edge == 1 else range(64, -1, -1)
        for n in steps:
            t=n/64
            px=x+size*(.02+.96*t)
            py=y+size*(.78-.56*t-.30*math.sin(math.pi*t))
            points.append((px,py+edge*size*.085*math.sin(math.pi*t)))
    draw.polygon(points,fill=color)

logo=Image.new("RGBA",(1320,384))
brush=ImageDraw.Draw(logo)
arc(brush,24,40,307,(123,209,255,255))
brush.text((365,181),BRAND_NAME,anchor="lm",font=font(145),fill=(239,245,252,255))
logo.resize((440,128),Image.Resampling.LANCZOS).save(out.with_name("night-arc-logo.png"))

with out.open("w", encoding="ascii") as f:
    def emit(name, im):
        f.write(f"static const unsigned char {name}[] = {{\n")
        for y in range(im.height):
            f.write(",".join(map(str, im.crop((0,y,im.width,y+1)).tobytes())) + ",\n")
        f.write("};\n")
    for scale in (1, 2):
        suffix="" if scale==1 else "_uhd"
        def canvas(w,h):
            return Image.new("L",(w*scale,h*scale))
        def label(im,x,y,text,size,ink):
            ImageDraw.Draw(im).text((x*scale,y*scale),text,font=font(size*scale),fill=ink)
        for name, fmt in [("film","3840 × 2160   ·   24p   ·   PQ"),("menu","1920 × 1080   ·   60p   ·   SDR")]:
            im=canvas(528,120)
            arc(ImageDraw.Draw(im),18*scale,10*scale,34*scale,246)
            label(im,64,9,f"{BRAND_NAME}   /   原生直通",24,246)
            label(im,20,48,fmt,22,231)
            label(im,20,87,"方向键  选择      Enter  确定      Esc  返回",16,184)
            emit(name+suffix,im)
        for selected,name in enumerate(("nav_signal","nav_settings")):
            im=canvas(528,156)
            label(im,20,9,BRAND_NAME,25,246)
            for n,caption in enumerate(("当前状态","系统设置")):
                label(im,20,63+38*n,("›   " if n==selected else "     ")+caption,21,245 if n==selected else 192)
            emit(name+suffix,im)
        im=canvas(528,240)
        label(im,20,8,"当前状态",25,246)
        for y,caption in [(54,"HDMI 输入"),(119,"处理方式"),(169,"HDMI 输出")]:
            label(im,20,y,caption,19,186)
        label(im,146,118,"原生直通",21,240)
        emit("current_status"+suffix,im)
        glyphs=canvas(12*95,26)
        for i in range(95):
            tile=canvas(24,26)
            label(tile,0,1,chr(32+i),18,238)
            w=max(1,round(font(18*scale).getlength(chr(32+i))))
            glyphs.paste(tile.crop((0,0,min(w,24*scale),26*scale)).resize((min(w,12*scale),26*scale)),(12*i*scale,0))
        emit("ascii_glyphs"+suffix,glyphs)
        names=[]
        for i in range(10):
            im=canvas(15,28)
            label(im,0,0,str(i),23,246)
            names.append("digit"+str(i)+suffix)
            emit(names[-1],im)
        f.write("static const unsigned char *digits"+suffix+"[] = {"+",".join(names)+"};\n")

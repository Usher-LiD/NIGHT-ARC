"""Build the resident probe from the previously verified Mali setup and shader."""
from pathlib import Path
import os
import sys
here = Path(__file__).parent
gpu = here.parent / 'gpu'
old = Path(sys.argv[1]).read_text()
# Only borrow constants and common GL/EGL helpers, not the synthetic test runner.
prefix = old[:old.index("def main():")]
device = (gpu/'full_frame_device.py').read_text()
start = device.index("        gpuproc(lib, 'glEGLImageTargetTexture2DOES'")
device = device[:start] + device[device.index('        bind(GL_TEXTURE_2D, tex[1])', start):]
start = device.index('        if draw_probe is not None:')
device = device[:start] + """        uniform(shift, 0)
        if os.environ.get("NIGHT_ARC_MAP"):
            mapping = Mapping(lib, tex[1], tex[0], fb.value, prog)
            try:
                mapping.warm()
                if os.environ.get("NIGHT_ARC_MAP_CHECK") != "1":
                    resident_loop(lib, dpy, draw, error, mapping)
            finally:
                mapping.destroy(mapping.ctx)
        else:
            resident_loop(lib, dpy, draw, error)
""" + device[device.index('    finally:\n        current',start):device.index('cleanup = {}')]
unpack='amly422-two-fetch.glsl' if sys.argv[3:]==['--reference-pipeline'] and os.environ.get('NIGHT_ARC_UNPACK_TRIAL')=='two-fetch' else 'amly422.glsl'
source = '\n'.join([prefix, 'AMLY = '+repr((gpu/unpack).read_text()),
                    'AMLY_TWO_FETCH = '+repr((gpu/'amly422-two-fetch.glsl').read_text()),
                    device, (gpu/'placebo/interop.py').read_text(),
                    (here/'resident-loop.py').read_text()])
compile(source,'stream-gpu.py','exec')
if sys.argv[3:]==['--foreground-reader']:
    anchor='                    resident_loop(lib, dpy, draw, error, mapping)'
    assert source.count(anchor)==1
    source=source.replace(anchor,'                    with foreground_output(lib,dpy,mapping,os.environ["NIGHT_ARC_PRESENT_SOCKET"]) as output:\n                        resident_loop(lib,dpy,draw,error,mapping,output)')
    pos=source.rindex("\nrun()")
    source=source[:pos]+"\n"+(gpu/'placebo/scanout-target.py').read_text()+source[pos:]
    compile(source,'foreground-reader.py','exec')
if sys.argv[3:] in (['--mapped-target'],['--handoff'],['--reference-pipeline']):
    pos=source.rindex("\nrun()")
    probe=(gpu/'placebo/scanout-target.py').read_text()
    invoke="check_scanout_target(lib,dpy,mapping)"
    if sys.argv[3:]==['--reference-pipeline']:
        import base64
        name={'interleaved':'reference-51-60-stress.zip','unequal':'reference-51-60-unequal.zip',
              'grain':'reference-51-60-grain.zip','dense':'reference-51-60-dense.zip',
              'uniform':'reference-51-60.zip'}[os.environ.get('NIGHT_ARC_ATLAS_LAYOUT','uniform')]
        archive=(gpu/'placebo'/name).read_bytes()
        probe+="\nREFERENCE_ZIP="+repr(base64.b64encode(archive))+"\n"
        probe+=(gpu/'placebo/pair-writer.py').read_text()
        probe+=(gpu/'placebo/check-reference-pipeline.py').read_text()
        invoke="check_reference_pipeline(lib,dpy,mapping)"
    if sys.argv[3:]==['--handoff']:
        probe+="\nimport types\npresentation=types.ModuleType('presentation')\nsys.modules['presentation']=presentation\n"
        probe+="exec("+repr((here/'appliance/presentation.py').read_text())+",presentation.__dict__)\n"
        probe+=(gpu/'placebo/check-handoff.py').read_text()
        invoke="check_handoff(lib,dpy,mapping)"
    source=source[:pos]+"\n"+probe+source[pos:]
    source=source.replace("                mapping.warm()","                mapping.warm()\n                "+invoke)
    compile(source,'mapped-target.py','exec')
if sys.argv[3:] in (['--native-profile'],['--pack-profile'],['--scanout-target']):
    # Reuse the device's EGL context setup, before allocating capture resources.
    anchor = "        tex = (u*2)()"
    pos = source.index(anchor, source.index("def sample_raw40("))
    pack=sys.argv[3:] == ['--pack-profile']
    call=("check_pack(lib,pack_fragment,360,int(os.environ.get('PACK_PADDING','64')),"
          "os.environ.get('PACK_SPLIT')=='1')") if pack else "native_profile(lib)"
    target=sys.argv[3:]==['--scanout-target']
    if target: call="check_scanout_target(lib,dpy)"
    source = source[:pos] + f"        {call}\n        return\n" + source[pos:]
    pos = source.rindex("\nrun()")
    if pack:
        profile=(gpu/'placebo/check-output-pack.py').read_text().split('if __name__==')[0]
        profile+="\npack_fragment="+repr((gpu/'placebo/pack-ab30.frag').read_bytes())
    elif target:
        profile=(gpu/'placebo/scanout-target.py').read_text()
    else:
        profile=(gpu/'placebo/native-profile.py').read_text()+"\n"+(gpu/'placebo/subtitle-profile.py').read_text()
    source = source[:pos] + "\n" + profile + source[pos:]
    compile(source,'native-profile.py','exec')
Path(sys.argv[2]).write_text(source)

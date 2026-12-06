"""Exercise the release reader's toggle races and fence-failure paths without HDMI."""
import ast
import ctypes
import io
from pathlib import Path
import struct
import time
from types import SimpleNamespace
from unittest.mock import Mock


def simulate(schedule, fail_at=None):
    events = []
    current = 0
    request = False
    pending = False

    def mark(action):
        events.append((current, action))

    def notices(ctl, timing, peer, source):
        nonlocal current, request
        for current, (before, after) in enumerate(schedule, 1):
            assert not pending
            request = before
            source(current)
            yield 0, current, 0
        raise SystemExit(75)

    def grant():
        nonlocal request
        request = schedule[current-1][1]
        return b'\0'

    def queue():
        nonlocal pending
        assert not pending and (current, 'source') in events
        pending = True
        mark('queue')

    def drain():
        nonlocal pending
        assert pending
        pending = False
        mark('read')

    def render(*args):
        if pending:
            drain()
        else:
            mark('serial')
        mark('render')

    def ioctl(fd, op, buf, mutate=False):
        if op == 0x40204c75:
            return 10
        if op == 0x40204c76:
            mark('return')
        elif op == 0xc0383e04:
            mark('status')
            ok = (current, len([a for n, a in events if n == current and a == 'status'])) != fail_at
            struct.pack_into('=iII', buf, 32, int(ok), 0, 0)
        else:
            raise AssertionError(op)

    p = Mock()
    p.poll.return_value = [(17, 1)]
    def apply_source(seq):
        assert seq == current
        mark('source')

    cls = SimpleNamespace(source_record=None, decode_source=True, live_volume=False,
                          frame_policy=None, unpack_source=lambda: mark('unpack'),
                          set_hdmi_source=apply_source,
                          queue_frame_stats=queue, finish_frame_stats=drain,
                          map_pairs=render, stage_mark=lambda stage: None)
    def send(packet):
        assert struct.unpack_from('=Q', packet, 1)[0] == current
        mark('native' if packet[9:] == b'N' else 'mapped')

    bindings = dict(C=ctypes, PLAYBACK=True, EPOCH=1, PAIRS=1,
                    os=SimpleNamespace(environ=dict(NIGHT_ARC_EARLY_NATIVE_STATS='1',
                                       NIGHT_ARC_FILM_ENTRY='1'), close=lambda fd: None),
                    Path=lambda path: SimpleNamespace(is_file=lambda: request),
                    sys=SimpleNamespace(argv=['reader','/tmp','1','queue']),
                    select=SimpleNamespace(poll=lambda: p, POLLIN=1),
                    struct=struct, fcntl=SimpleNamespace(ioctl=ioctl),
                    open=lambda *args, **kwargs: io.BytesIO(),
                    queue_notices=notices, clock=time.monotonic_ns,
                    gpuproc=lambda lib,name,*args: (lambda *a: 17 if name=='eglDupNativeFenceFDANDROID' else 1),
                    fun=lambda *args: (lambda *a: None))
    for name in ('EGL_WIDTH W EGL_HEIGHT H EGL_LINUX_DRM_FOURCC_EXT DRM_FORMAT_ABGR8888 '
                 'EGL_DMA_BUF_PLANE0_FD_EXT EGL_DMA_BUF_PLANE0_OFFSET_EXT EGL_DMA_BUF_PLANE0_PITCH_EXT '
                 'PITCH EGL_NONE EGL_LINUX_DMA_BUF_EXT GL_TEXTURE_2D').split():
        bindings[name] = 1
    source = Path(__file__).with_name('resident-loop.py').read_text()
    node, = [n for n in ast.parse(source).body if getattr(n,'name',None)=='resident_loop']
    exec(ast.get_source_segment(source,node), bindings)
    try:
        bindings['resident_loop'](None, None, None, lambda: 0, cls, (grant,send,None))
    except SystemExit as exc:
        assert exc.code == 75 and fail_at is None and not pending
    except RuntimeError as exc:
        assert str(exc) == 'Invalid fence status' and fail_at
    else:
        raise AssertionError('Expected end of input')
    return [[action for n, action in events if n==k] for k in range(1,current+1)]


steady, cancel, bypass, enable, resume = simulate([(1,1),(1,0),(0,0),(0,1),(1,1)])
assert steady == resume == ['unpack','source','queue','status','return','read','render','status','mapped']
assert cancel == ['unpack','source','queue','status','return','read','native']
assert bypass == ['unpack','status','return','source','native']
assert enable == ['unpack','status','return','source','serial','render','status','mapped']
assert 'return' not in simulate([(1,1)], (1,1))[0]
assert 'mapped' not in simulate([(1,1)], (1,2))[0]
print('PASS: both toggle edges, resumed mapping, and both rejected fence completions')

"""NIGHT ARC settings backends. Commands run directly on the appliance."""
from pathlib import Path
import os
import re
import select
import subprocess
import time

def run(*args, timeout=15):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    output = (result.stdout + result.stderr).strip()
    if result.returncode or re.search(r"^(Error|Failed to|Error /net/)", output, re.M):
        raise RuntimeError(output[:200] or args[0]+" failed")
    return output

def technologies():
    result = {}
    for block in run("connmanctl","technologies").split("/net/connman/technology/")[1:]:
        result[block.splitlines()[0].strip()] = "Powered = True" in block
    return result

def connections():
    result = []
    for line in run("connmanctl","services").splitlines():
        m=re.match(r"^([ *AOR]{0,5})\s*(.*?)\s+((?:wifi|ethernet)_[a-zA-Z0-9_]+)$",line)
        if m:
            flags,name,ident=m.groups()
            result.append((name or "隐藏网络",ident,"R" in flags or "O" in flags,"*" in flags))
    return result

def devices():
    return [(s[1],s[2]) for line in run("bluetoothctl","devices").splitlines()
            if len(s:=line.split(None,2))==3 and s[0]=="Device" and re.fullmatch(r"(?:[\dA-Fa-f]{2}:){5}[\dA-Fa-f]{2}",s[1])]

def ssh(enabled):
    active=Path("/storage/.cache/services/sshd.conf")
    disabled=active.with_suffix(".disabled")
    source,target=(disabled,active) if enabled else (active,disabled)
    moved=source.exists()
    if moved:
        os.replace(source,target)
    elif enabled:
        active.touch(mode=0o600,exist_ok=True)
    try:
        run("systemctl","start" if enabled else "stop","sshd")
        actual=subprocess.run(["systemctl","is-active","--quiet","sshd"]).returncode==0
        if actual!=enabled: raise RuntimeError("SSH 状态未改变")
    except Exception:
        if moved: os.replace(target,source)
        elif enabled: active.unlink(missing_ok=True)
        raise

def connect_wifi(ident,password):
    # An interactive ConnMan agent supplies credentials only when requested.
    if not re.fullmatch(r"wifi_[a-zA-Z0-9_]+",ident): raise ValueError("Wi-Fi service")
    import pty
    master,slave=pty.openpty()
    proc=subprocess.Popen(["connmanctl"],stdin=slave,stdout=slave,stderr=slave,close_fds=True)
    os.close(slave)
    history=b""
    phase=0
    try:
        deadline=time.monotonic()+50
        while time.monotonic()<deadline and proc.poll() is None:
            if not select.select([master],[],[],.4)[0]: continue
            history=(history+os.read(master,4096))[-12000:]
            if phase==0 and b"connmanctl>" in history:
                os.write(master,b"agent on\n"); phase=1
            elif phase==1 and b"Agent registered" in history:
                os.write(master,("connect "+ident+"\n").encode()); phase=2
            elif phase==2 and b"Passphrase" in history and re.search(rb"Passphrase[^\n]*:\s*$",history):
                os.write(master,password.encode()+b"\n"); phase=3
            elif phase>=2 and b"Connected "+ident.encode() in history: return
            elif phase>=2 and (b"Error " in history or b"failed" in history.lower()):
                raise RuntimeError("连接失败，请检查密码和网络")
            else: continue
            history=b""
        raise RuntimeError("等待网络连接超时")
    finally:
        proc.terminate()
        try: proc.wait(2)
        except subprocess.TimeoutExpired: proc.kill(); proc.wait()
        os.close(master)

def fields(path):
    try: lines=Path(path).read_text().splitlines()
    except OSError: return {}
    return {k.strip():v.strip() for s in lines if ":" in s for k,v in [s.split(":",1)]}

def status():
    rx=fields("/sys/class/hdmirx/hdmirx0/info")
    tx=fields("/sys/class/amhdmitx/amhdmitx0/config")
    hz=int(rx.get("Frame Rate","0") or 0)/100
    return [("HDMI 输入",f"{rx.get('Hactive','—')} × {rx.get('Vactive','—')}    {hz:.2f} Hz" if hz else "等待信号"),
            ("输入格式","   ".join((rx.get("Color Space","—").split("-")[-1],rx.get("HDR EOTF","—").replace("SMPTE_ST_2048","PQ")))),
            ("当前画面","NIGHT ARC 系统设置"),
            ("HDMI 输出",tx.get("VIC","—").split(" ",1)[-1]),
            ("输出格式","   ".join(tx.get(k,"—") for k in ("Colourspace","Colour depth","EOTF")))]

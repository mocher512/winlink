"""WinLink Tray v2.2.0 — Windows System Tray Controller & Home Assistant MQTT Agent.

Replaces BOTH HASS.Agent and ClickMonitorDDC on any Windows 10/11 PC:
- Dynamic live brightness number (0-100) in the Windows System Tray icon
- Click tray icon -> dark floating popup with:
  * Live CPU, RAM, and GPU usage bar (updates every 2s)
  * Smooth sliders for brightness (All / External DDC-CI / Laptop WMI) & Windows Volume
  * Quick brightness presets (20 / 50 / 80 / 100%)
  * Media controls (Prev / Play-Pause / Next)
  * Power & display actions (Mute, Screen Off, Lock, Sleep)
- Full Home Assistant MQTT Auto-Discovery (unique device per PC hostname).
"""
import ctypes
from ctypes import wintypes as wt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
from pathlib import Path
from tkinter import ttk

import paho.mqtt.client as mqtt
import psutil
import pystray
import screen_brightness_control as sbc
import win32gui
from comtypes import CoInitialize
from PIL import Image, ImageDraw, ImageFont
from pycaw.pycaw import AudioUtilities

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "winlink.log"
TRIGGER_PATH = BASE_DIR / ".open_popup"

# Enable Per-Monitor DPI Awareness V2 so cursor & tray coordinates match 1:1 on 4K/scaled monitors
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logging.getLogger("screen_brightness_control").setLevel(logging.ERROR)
log = logging.getLogger("winlink")

def load_config() -> dict:
    defaults = {
        "host": "192.168.1.70",
        "port": 1883,
        "user": "",
        "password": "",
        "device_name": socket.gethostname(),
        "poll_interval": 4,
        "audio_keepalive": True,
        "auto_brightness": False,
        "remote_input": True,
        "remote_port": 8765,
        "lhm_enabled": True,
        "send_temps": True,
        "send_power": True,
        "send_network": True,
        "send_disk": True,
        "send_window": True,
        "bri_ext_offset": 0,
        "bri_ext_multiplier": 1.0,
        "bri_ext_min": 0,
        "bri_ext_max": 100,
        "bri_laptop_min": 0,
        "bri_laptop_max": 100,
        "bri_sys_min": 0,
        "bri_sys_max": 100,
        "sync_laptop_keys": True,
    }
    try:
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            defaults.update(data)
    except Exception as ex:
        log.error("Config load error: %s", ex)
    return defaults


_cfg = load_config()
HOSTNAME = (_cfg.get("device_name") or socket.gethostname()).strip() or socket.gethostname()
SLUG = re.sub(r"[^a-z0-9]+", "_", HOSTNAME.lower()).strip("_") or "winpc"
DEV_ID = f"winlink_{SLUG}"
DEV_NAME = f"{HOSTNAME} WinLink"
PREFIX = f"winlink/{SLUG}"
DISC_PREFIX = "homeassistant"
AVAIL_TOPIC = f"{PREFIX}/status"

DEVICE_INFO = {
    "identifiers": [DEV_ID],
    "name": DEV_NAME,
    "manufacturer": "WinLink",
    "model": f"Windows MQTT + Tray Agent ({HOSTNAME})",
    "sw_version": "2.7.4",
}

STARTUP_LNK = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "WinLink.lnk"


def get_autostart_enabled() -> bool:
    return STARTUP_LNK.exists()


def set_autostart_enabled(enabled: bool) -> None:
    try:
        if enabled:
            pyw = BASE_DIR / ".venv" / "Scripts" / "pythonw.exe"
            target = str(pyw if pyw.exists() else Path(sys.executable))
            ps = (
                f"$ws = New-Object -ComObject WScript.Shell; "
                f"$s = $ws.CreateShortcut('{STARTUP_LNK}'); "
                f"$s.TargetPath = '{target}'; "
                f"$s.Arguments = '\"{BASE_DIR / 'winlink.py'}\"'; "
                f"$s.WorkingDirectory = '{BASE_DIR}'; "
                f"$s.Description = 'WinLink Tray & Home Assistant Agent'; "
                f"$s.Save()"
            )
            subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps], check=False)
        else:
            if STARTUP_LNK.exists():
                STARTUP_LNK.unlink()
    except Exception as ex:
        log.error("Autostart toggle error: %s", ex)


def restart_self() -> None:
    global _mutex_handle
    try:
        stop_audio_keepalive()
        stop_remote_input_server()
        if _mqtt_client and _state["mqtt_connected"]:
            _mqtt_client.publish(AVAIL_TOPIC, "offline", qos=1, retain=True)
            time.sleep(0.15)
        if _mutex_handle:
            ctypes.windll.kernel32.CloseHandle(_mutex_handle)
            _mutex_handle = None
        pyw = BASE_DIR / ".venv" / "Scripts" / "pythonw.exe"
        exe = str(pyw if pyw.exists() else Path(sys.executable))
        subprocess.Popen(
            [exe, str(BASE_DIR / "winlink.py")],
            cwd=str(BASE_DIR),
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
    except Exception as ex:
        log.error("Restart spawn error: %s", ex)
    _stop_event.set()
    _ui_queue.put("quit")
    if _tray_icon is not None:
        try:
            _tray_icon.stop()
        except Exception:
            pass
    os._exit(0)

VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002

_brightness_lock = threading.Lock()
_state = {
    "bri_all": 100,
    "bri_laptop": 100,
    "bri_ext": 100,
    "has_laptop": False,
    "has_ext": False,
    "ext_name": "Monitor zew.",
    "monitors": 1,
    "volume": 25,
    "muted": False,
    "playing": False,
    "cpu": 0.0,
    "ram": 0.0,
    "gpu": 0.0,
    "cpu_temp": None,
    "gpu_temp": None,
    "disk_temp": None,
    "fan_rpm": None,
    "cpu_power": None,
    "mqtt_connected": False,
    "auto_brightness": True,
    "auto_paused": False,
    "lg32_sync": True,
    "display_on": True,
    "keep_awake_screen_off": False,
}
_tray_icon = None
_mqtt_client = None
_popup_root = None
_settings_root = None
_tk_root = None
_ui_queue: queue.Queue = queue.Queue()
_stop_event = threading.Event()
_mutex_handle = None


def _ensure_single_instance() -> bool:
    global _mutex_handle
    kernel32 = ctypes.windll.kernel32
    _mutex_handle = kernel32.CreateMutexW(None, False, "Local\\WinLinkTraySingleInstanceMutex")
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return False
    return True


# ---------------------------------------------------------------------------
# Proper 64-bit safe SendInput (sizeof(INPUT) == 40 on x64) for Media Keys
# ---------------------------------------------------------------------------
class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("ii", _INPUT_UNION)]


def send_media_key(vk_code: int) -> None:
    try:
        user32 = ctypes.windll.user32
        scan = user32.MapVirtualKeyW(vk_code, 0)
        down = _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk_code, wScan=scan, dwFlags=0, time=0, dwExtraInfo=0)))
        up = _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk_code, wScan=scan, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)))
        arr = (_INPUT * 2)(down, up)
        sent = user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        if sent != 2:
            # Fallback to keybd_event without EXTENDEDKEY
            user32.keybd_event(vk_code, scan, 0, 0)
            time.sleep(0.03)
            user32.keybd_event(vk_code, scan, KEYEVENTF_KEYUP, 0)
        log.info("Media key 0x%02X sent (SendInput=%s)", vk_code, sent)
    except Exception as ex:
        log.error("Media key error: %s", ex)


# ---------------------------------------------------------------------------
# Browser Touchpad & Keyboard HTTP Server (native 64-bit SendInput, port 8765)
# ---------------------------------------------------------------------------
INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_UNICODE = 0x0004

_SPECIAL_VKS = {
    "enter": 0x0D, "backspace": 0x08, "tab": 0x09, "esc": 0x1B, "space": 0x20,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "del": 0x2E,
    "win": 0x5B, "home": 0x24, "end": 0x23, "pgup": 0x21, "pgdn": 0x22,
    "back": 0xA6, "ctrl": 0x11,
}


def _send_mouse_move(dx: int, dy: int) -> None:
    inp = _INPUT(type=INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dx=int(dx), dy=int(dy), mouseData=0, dwFlags=MOUSEEVENTF_MOVE, time=0, dwExtraInfo=0)))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_mouse_click(btn: str = "left", double: bool = False) -> None:
    flags_map = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }
    dn, up = flags_map.get(btn, flags_map["left"])
    for _ in range(2 if double else 1):
        arr = (_INPUT * 2)(
            _INPUT(type=INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=dn))),
            _INPUT(type=INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=up))),
        )
        ctypes.windll.user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        if double:
            time.sleep(0.04)


def _send_mouse_button(btn: str, down: bool) -> None:
    flags_map = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }
    dn, up = flags_map.get(btn, flags_map["left"])
    inp = _INPUT(type=INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=dn if down else up)))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_mouse_scroll(delta: int) -> None:
    d = max(-1200, min(1200, int(delta)))
    inp = _INPUT(type=INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(mouseData=ctypes.c_uint32(d).value, dwFlags=MOUSEEVENTF_WHEEL)))
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_unicode_text(text: str) -> None:
    user32 = ctypes.windll.user32
    for ch in text:
        if ch == "\n":
            _send_special_key("enter")
            continue
        code = ord(ch)
        arr = (_INPUT * 2)(
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))),
        )
        user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))


def _send_special_key(name: str) -> None:
    user32 = ctypes.windll.user32
    if name == "alttab":
        arr = (_INPUT * 4)(
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x12))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x09))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x09, dwFlags=KEYEVENTF_KEYUP))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x12, dwFlags=KEYEVENTF_KEYUP))),
        )
        user32.SendInput(4, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        return
    if name == "ctrltab":
        arr = (_INPUT * 4)(
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x11))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x09))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x09, dwFlags=KEYEVENTF_KEYUP))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x11, dwFlags=KEYEVENTF_KEYUP))),
        )
        user32.SendInput(4, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        return
    vk = _SPECIAL_VKS.get(name.lower())
    if vk:
        scan = user32.MapVirtualKeyW(vk, 0)
        arr = (_INPUT * 2)(
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=0))),
            _INPUT(type=INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=KEYEVENTF_KEYUP))),
        )
        user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(_INPUT))


_TOUCHPAD_HTML = """<!doctype html>
<html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>WinLink Touchpad</title>
<style>
*{box-sizing:border-box;-webkit-user-select:none;user-select:none;touch-action:none}
html,body{margin:0;padding:6px;background:#141820;color:#e6edf3;font-family:system-ui,-apple-system,sans-serif;height:100%;overflow:hidden;display:flex;flex-direction:column;gap:6px}
#pad{flex:1;min-height:150px;background:radial-gradient(circle at 50% 45%,#222a38,#181e29);border:1px solid #303b4f;border-radius:12px;display:flex;align-items:center;justify-content:center;color:#6c7b95;font-size:13px;text-align:center;position:relative}
.row{display:flex;gap:5px}
button{flex:1;background:#232c3d;color:#e6edf3;border:1px solid #334057;border-radius:8px;padding:8px 4px;font-size:12px;font-weight:600;cursor:pointer}
button:active{background:#344461}
.kb{display:flex;gap:5px}
input{flex:1;background:#1d2432;color:#fff;border:1px solid #334057;border-radius:8px;padding:8px 10px;font-size:14px;-webkit-user-select:text;user-select:text;touch-action:auto;outline:none}
.send{flex:0 0 auto;padding:8px 14px;background:#1f6f43;border-color:#2c8f58}
</style></head><body>
<div id="pad">Touchpad<br><span style="font-size:11px;opacity:.7">1 palec: ruch / klik · 2×stuk+trzymaj: przeciągnij · 2 palce: scroll / PPM</span></div>
<div class="row">
  <button onclick="api('/click',{btn:'left'})">LPM</button>
  <button id="dragBtn" onclick="toggleDrag()">Przeciągnij</button>
  <button onclick="api('/click',{btn:'right'})">PPM</button>
  <button onclick="api('/scroll',{delta:240})">▲</button>
  <button onclick="api('/scroll',{delta:-240})">▼</button>
</div>
<div class="kb">
  <input id="txt" type="text" placeholder="Wpisz tekst na komputerze..." autocomplete="off">
  <button class="send" onclick="sendTxt()">Wyślij</button>
</div>
<div class="row" data-wl-keys="2">
  <button onclick="api('/key',{key:'back'})">← Wstecz</button>
  <button onclick="api('/key',{key:'space'})" style="flex:1.5">Spacja</button>
  <button onclick="api('/key',{key:'enter'})">Enter ↵</button>
  <button onclick="api('/key',{key:'backspace'})">⌫</button>
</div>
<div class="row">
  <button onclick="api('/key',{key:'esc'})">Esc</button>
  <button onclick="api('/key',{key:'win'})">Win</button>
  <button onclick="api('/key',{key:'alttab'})">Alt+Tab</button>
  <button onclick="api('/key',{key:'ctrltab'})">Ctrl+Tab</button>
  <button onclick="api('/key',{key:'ctrl'})">Ctrl</button>
</div>
<script>
function api(p,b){fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}).catch(()=>{})}
const txt=document.getElementById('txt');
const dragBtn=document.getElementById('dragBtn');
let dragLock=false,tapDrag=false,pendingSecond=false,clickTimer=null,holdTimer=null;
window.__wlNativeTapDrag=true;
function setDragUI(on){dragBtn.style.background=on?'#d97706':'';dragBtn.style.borderColor=on?'#f59e0b':'';dragBtn.textContent=on?'Upuść':'Przeciągnij';if(typeof pad!=='undefined'&&pad){pad.style.borderColor=on?'#f59e0b':'#303b4f';pad.style.boxShadow=on?'inset 0 0 18px rgba(245,158,11,0.28)':'';}}
function startTapDrag(){if(tapDrag)return;pendingSecond=false;if(holdTimer){clearTimeout(holdTimer);holdTimer=null;}tapDrag=true;api('/mouse_down',{btn:'left'});setDragUI(true);if(navigator.vibrate)navigator.vibrate(18);}
function toggleDrag(){dragLock=!dragLock;api(dragLock?'/mouse_down':'/mouse_up',{btn:'left'});setDragUI(dragLock);}
function sendTxt(){if(!txt.value)return;api('/type',{text:txt.value});txt.value='';}
txt.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();if(txt.value){sendTxt();}else{api('/key',{key:'enter'});}}});
const pad=document.getElementById('pad');
let pts=new Map(),last=null,moved=0,startT=0,maxF=0,accX=0,accY=0,accS=0,flushing=false;
function flush(){
  flushing=false;
  const dx=Math.trunc(accX),dy=Math.trunc(accY),ds=Math.trunc(accS);
  accX-=dx;accY-=dy;accS-=ds;
  if(dx||dy)api('/move',{dx,dy});
  if(ds)api('/scroll',{delta:ds});
}
function sched(){if(!flushing){flushing=true;requestAnimationFrame(flush);}}
pad.addEventListener('pointerdown',e=>{
  pad.setPointerCapture(e.pointerId);
  pts.set(e.pointerId,{x:e.clientX,y:e.clientY});
  if(pts.size===1){
    moved=0;startT=Date.now();maxF=1;last={x:e.clientX,y:e.clientY};
    if(!dragLock && clickTimer){
      clearTimeout(clickTimer);clickTimer=null;
      pendingSecond=true;
      holdTimer=setTimeout(()=>{if(pendingSecond&&pts.size===1)startTapDrag();},160);
    }
  }else{
    if(pendingSecond){pendingSecond=false;if(holdTimer){clearTimeout(holdTimer);holdTimer=null;}}
    maxF=Math.max(maxF,pts.size);last=avg();
  }
});
pad.addEventListener('pointermove',e=>{
  if(!pts.has(e.pointerId))return;
  pts.set(e.pointerId,{x:e.clientX,y:e.clientY});
  const cur=avg();
  if(last){
    const dx=cur.x-last.x,dy=cur.y-last.y;
    moved+=Math.hypot(dx,dy);
    if(pendingSecond && moved>6)startTapDrag();
    if(pts.size===1){const spd=Math.min(3.0,1.35+Math.hypot(dx,dy)*0.04);accX+=dx*spd;accY+=dy*spd;sched();}
    else if(pts.size>=2){accS-=dy*6;sched();}
  }
  last=cur;
});
function endPtr(e){
  pts.delete(e.pointerId);
  if(pts.size===0){
    const dt=Date.now()-startT;
    if(holdTimer){clearTimeout(holdTimer);holdTimer=null;}
    if(tapDrag){
      tapDrag=false;api('/mouse_up',{btn:'left'});setDragUI(dragLock);
    }else if(pendingSecond){
      pendingSecond=false;
      api('/click',{btn:'left'});
      setTimeout(()=>api('/click',{btn:'left'}),35);
    }else if(moved<22&&dt<340){
      if(dragLock){dragLock=false;api('/mouse_up',{btn:'left'});setDragUI(false);}
      else if(maxF>=2){api('/click',{btn:'right'});}
      else{clickTimer=setTimeout(()=>{clickTimer=null;api('/click',{btn:'left'});},240);}
    }
    last=null;maxF=0;
  }else{last=avg();}
}
pad.addEventListener('pointerup',endPtr);pad.addEventListener('pointercancel',endPtr);
function avg(){let x=0,y=0;pts.forEach(p=>{x+=p.x;y+=p.y});return {x:x/pts.size,y:y/pts.size};}
</script></body></html>"""

_http_server = None


def start_remote_input_server(port: int = 8765) -> None:
    global _http_server
    if _http_server is not None:
        return

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.end_headers()

        def do_GET(self):
            body = _TOUCHPAD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(min(length, 8192)) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8", errors="ignore"))
            except Exception:
                data = {}
            if self.path == "/move":
                _send_mouse_move(data.get("dx", 0), data.get("dy", 0))
            elif self.path == "/click":
                _send_mouse_click(data.get("btn", "left"), bool(data.get("double", False)))
            elif self.path == "/mouse_down":
                _send_mouse_button(data.get("btn", "left"), True)
            elif self.path == "/mouse_up":
                _send_mouse_button(data.get("btn", "left"), False)
            elif self.path == "/scroll":
                _send_mouse_scroll(data.get("delta", 0))
            elif self.path == "/type":
                _send_unicode_text(str(data.get("text", "")))
            elif self.path == "/key":
                _send_special_key(str(data.get("key", "")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._cors()
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    try:
        srv = ThreadingHTTPServer(("0.0.0.0", int(port)), Handler)
        _http_server = srv
        threading.Thread(target=srv.serve_forever, daemon=True, name="WinLinkTouchpad").start()
        log.info("Remote Touchpad/Keyboard server active on port %s", port)
    except Exception as ex:
        log.error("Remote Touchpad server failed on port %s: %s", port, ex)


def stop_remote_input_server() -> None:
    global _http_server
    if _http_server is not None:
        try:
            _http_server.shutdown()
            _http_server.server_close()
        except Exception:
            pass
        _http_server = None


# ---------------------------------------------------------------------------
# Universal Windows GPU Usage Reader via PDH (AMD / Intel / NVIDIA)
# ---------------------------------------------------------------------------
class _PDH_FMT_COUNTERVALUE(ctypes.Structure):
    _fields_ = [("CStatus", wt.DWORD), ("doubleValue", ctypes.c_double)]


class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [("szName", wt.LPWSTR), ("FmtValue", _PDH_FMT_COUNTERVALUE)]


class GpuMonitor:
    def __init__(self):
        self._pdh = None
        self._query = ctypes.c_void_p()
        self._counter = ctypes.c_void_p()
        self._ok = False
        try:
            self._pdh = ctypes.windll.pdh
            if self._pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._query)) == 0:
                if self._pdh.PdhAddEnglishCounterW(
                    self._query, r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(self._counter)
                ) == 0:
                    self._pdh.PdhCollectQueryData(self._query)
                    self._ok = True
        except Exception as ex:
            log.warning("GPU PDH init failed: %s", ex)

    def read(self) -> float:
        if not self._ok:
            return 0.0
        try:
            self._pdh.PdhCollectQueryData(self._query)
            buf_size = wt.DWORD(0)
            item_count = wt.DWORD(0)
            PDH_FMT_DOUBLE = 0x00000200
            self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, PDH_FMT_DOUBLE, ctypes.byref(buf_size), ctypes.byref(item_count), None
            )
            if buf_size.value == 0:
                return 0.0
            buf = ctypes.create_string_buffer(buf_size.value)
            res = self._pdh.PdhGetFormattedCounterArrayW(
                self._counter, PDH_FMT_DOUBLE, ctypes.byref(buf_size), ctypes.byref(item_count), buf
            )
            if res != 0:
                return 0.0
            items = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_COUNTERVALUE_ITEM_W))
            eng_sums: dict[str, float] = {}
            for i in range(item_count.value):
                name = items[i].szName or ""
                val = items[i].FmtValue.doubleValue
                if val <= 0:
                    continue
                m = re.search(r"engtype_([^)]+)", name)
                etype = m.group(1) if m else "other"
                eng_sums[etype] = eng_sums.get(etype, 0.0) + val
            # Windows Task Manager reports the maximum across engine types (3D, Copy, VideoDecode, etc.)
            best = max(eng_sums.values(), default=0.0)
            return round(min(100.0, best), 1)
        except Exception:
            return 0.0


_gpu_mon = GpuMonitor()


# ---------------------------------------------------------------------------
# LibreHardwareMonitor JSON API Reader (CPU/GPU/Disk Temp, Fan RPM, CPU Power)
# ---------------------------------------------------------------------------
def read_lhm_sensors(port: int = 8085) -> dict:
    out = {"cpu_temp": None, "gpu_temp": None, "disk_temp": None, "fan_rpm": None, "cpu_power": None, "cpu_freq": None}
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/data.json", timeout=0.8) as r:
            tree = json.loads(r.read().decode("utf-8", errors="ignore"))
    except Exception:
        return out

    def parse_num(s: str):
        m = re.search(r"(-?\d+(?:[.,]\d+)?)", str(s or ""))
        return float(m.group(1).replace(",", ".")) if m else None

    def walk(node, section=""):
        if not isinstance(node, dict):
            return
        text = str(node.get("Text", ""))
        low = text.lower()
        val = parse_num(node.get("Value", ""))
        cur_sec = section
        if any(k in low for k in ("amd ryzen", "intel core", "processor")):
            cur_sec = "cpu"
        elif any(k in low for k in ("radeon", "geforce", "nvidia", "intel arc", "graphics")):
            cur_sec = "gpu"
        elif any(k in low for k in ("nvme", "ssd", "hdd", "samsung", "wd ", "kingston", "micron", "crucial", "intel ssd")):
            cur_sec = "disk"

        if val is not None and not node.get("Children"):
            raw_v = str(node.get("Value", ""))
            if "°C" in raw_v or " C" in raw_v:
                if cur_sec == "cpu" and out["cpu_temp"] is None and any(k in low for k in ("package", "tctl", "tdie", "core (tctl", "average", "core")):
                    out["cpu_temp"] = round(val, 1)
                elif cur_sec == "gpu" and out["gpu_temp"] is None and any(k in low for k in ("core", "vr ", "hot spot", "temperature", "gpu")):
                    out["gpu_temp"] = round(val, 1)
                elif cur_sec == "disk" and out["disk_temp"] is None and "temp" in low:
                    out["disk_temp"] = round(val, 1)
            elif "RPM" in raw_v and out["fan_rpm"] is None and val > 0:
                out["fan_rpm"] = round(val)
            elif " W" in raw_v and cur_sec == "cpu" and out["cpu_power"] is None and any(k in low for k in ("package", "ppt", "total")):
                out["cpu_power"] = round(val, 1)
            elif "MHz" in raw_v and cur_sec == "cpu" and "core" in low and val > 100:
                out["cpu_freq"] = round(max(out["cpu_freq"] or 0.0, val))

        for ch in node.get("Children", []) or []:
            walk(ch, cur_sec)

    walk(tree)
    _state.update(out)
    return out


ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def screen_off() -> None:
    # Keep system awake (prevent Modern Standby S0 freeze/MQTT drop) while turning display off
    _state["keep_awake_screen_off"] = True
    ctypes.windll.kernel32.SetThreadExecutionState(ES_SYSTEM_REQUIRED)
    ctypes.windll.user32.SendMessageW(0xFFFF, 0x0112, 0xF170, 2)


def lock_screen() -> None:
    ctypes.windll.user32.LockWorkStation()


def suspend_pc(hibernate: bool = False) -> None:
    _state["keep_awake_screen_off"] = False
    ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
    stop_audio_keepalive()
    if _mqtt_client and _state["mqtt_connected"]:
        _mqtt_client.publish(AVAIL_TOPIC, "offline", qos=1, retain=True)
        time.sleep(0.25)
    if hibernate:
        subprocess.Popen(["shutdown", "/h"], creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        # On Modern Standby (S0) systems, SetSuspendState(False) falls back to S4 Hibernate!
        # Clearing ES_SYSTEM_REQUIRED + sending SC_MONITORPOWER=2 enters real Modern Standby (S0).
        ctypes.windll.user32.SendMessageW(0xFFFF, 0x0112, 0xF170, 2)


# ---------------------------------------------------------------------------
# Native Windows Display Power State Monitor (GUID_CONSOLE_DISPLAY_STATE)
# Detects monitor sleep/off while PC stays awake (0=Off, 1=On, 2=Dimmed)
# ---------------------------------------------------------------------------
class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [
        ("PowerSetting", _GUID),
        ("DataLength", wt.DWORD),
        ("Data", ctypes.c_ubyte * 1),
    ]


def _display_power_monitor_worker() -> None:
    WM_POWERBROADCAST = 0x0218
    PBT_POWERSETTINGCHANGE = 0x8013
    DEVICE_NOTIFY_WINDOW_HANDLE = 0x00000000
    # GUID_CONSOLE_DISPLAY_STATE = {6FE69556-704A-47A0-8F24-C28D936FDA47}
    guid_console = _GUID(
        0x6FE69556,
        0x704A,
        0x47A0,
        (ctypes.c_ubyte * 8)(0x8F, 0x24, 0xC2, 0x8D, 0x93, 0x6F, 0xDA, 0x47),
    )

    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_POWERBROADCAST and wparam == 0x0004:  # PBT_APMSUSPEND
            try:
                stop_audio_keepalive()
            except Exception:
                pass
            return 1
        if msg == WM_POWERBROADCAST and wparam == PBT_POWERSETTINGCHANGE and lparam:
            try:
                pbs = ctypes.cast(lparam, ctypes.POINTER(_POWERBROADCAST_SETTING)).contents
                if pbs.PowerSetting.Data1 == 0x6FE69556 and pbs.DataLength >= 1:
                    raw = int(pbs.Data[0])
                    is_on = raw != 0  # 0=Off, 1=On, 2=Dimmed
                    prev = _state.get("display_on", True)
                    _state["display_on"] = is_on
                    if is_on != prev:
                        log.info("Display power state changed -> %s (raw=%d)", "ON" if is_on else "OFF", raw)
                        if is_on:
                            # Release screen_off awake hold once display wakes back up
                            _state["keep_awake_screen_off"] = False
                    if _mqtt_client and _state["mqtt_connected"]:
                        _mqtt_client.publish(f"{PREFIX}/display_on", "ON" if is_on else "OFF", qos=1, retain=True)
            except Exception as ex:
                log.error("Display power event parse error: %s", ex)
            return 1
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    try:
        wc = win32gui.WNDCLASS()
        wc.lpfnWndProc = wnd_proc
        wc.lpszClassName = f"WinLinkDisplayPowerMon_{os.getpid()}"
        wc.hInstance = win32gui.GetModuleHandle(None)
        cls_atom = win32gui.RegisterClass(wc)
        hwnd = win32gui.CreateWindowEx(0, cls_atom, "WinLinkDisplayPowerMon", 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)

        reg_fn = ctypes.windll.user32.RegisterPowerSettingNotification
        reg_fn.argtypes = [wt.HANDLE, ctypes.POINTER(_GUID), wt.DWORD]
        reg_fn.restype = wt.HANDLE
        hnotify = reg_fn(hwnd, ctypes.byref(guid_console), DEVICE_NOTIFY_WINDOW_HANDLE)
        if not hnotify:
            log.warning("RegisterPowerSettingNotification failed (err=%s)", ctypes.get_last_error())
        else:
            log.info("Display power monitor active (hwnd=%s)", hwnd)

        msg = wt.MSG()
        get_msg = ctypes.windll.user32.GetMessageW
        while not _stop_event.is_set():
            r = get_msg(ctypes.byref(msg), hwnd, 0, 0)
            if r <= 0:
                break
            ctypes.windll.user32.TranslateMessage(ctypes.byref(msg))
            ctypes.windll.user32.DispatchMessageW(ctypes.byref(msg))
    except Exception as ex:
        log.error("Display power monitor worker error: %s", ex)


# ---------------------------------------------------------------------------
# Ultra-lightweight Audio Keep-Alive (-46 dBFS 18 Hz subsonic sine via winmm.dll)
# Prevents USB DAC / Arylic Up2Stream auto-mute delay even at low Windows volume!
# ---------------------------------------------------------------------------
class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wt.WORD), ("nChannels", wt.WORD), ("nSamplesPerSec", wt.DWORD),
        ("nAvgBytesPerSec", wt.DWORD), ("nBlockAlign", wt.WORD), ("wBitsPerSample", wt.WORD),
        ("cbSize", wt.WORD),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_char_p), ("dwBufferLength", wt.DWORD), ("dwBytesRecorded", wt.DWORD),
        ("dwUser", ctypes.c_size_t), ("dwFlags", wt.DWORD), ("dwLoops", wt.DWORD),
        ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t),
    ]


_ka_lock = threading.Lock()
_ka_state = {"hwo": None, "hdr": None, "buf": None, "dev_id": None}


def start_audio_keepalive() -> None:
    with _ka_lock:
        if _ka_state["hwo"] is not None:
            return
        try:
            import math
            import struct
            winmm = ctypes.windll.winmm
            WAVE_MAPPER = 0xFFFFFFFF
            WAVE_FORMAT_PCM = 1
            WHDR_BEGINLOOP = 0x00000004
            WHDR_ENDLOOP = 0x00000008

            sr = 44100
            wfx = _WAVEFORMATEX(
                wFormatTag=WAVE_FORMAT_PCM, nChannels=2, nSamplesPerSec=sr,
                nAvgBytesPerSec=sr * 4, nBlockAlign=4, wBitsPerSample=16, cbSize=0,
            )
            hwo = ctypes.c_void_p()
            if winmm.waveOutOpen(ctypes.byref(hwo), WAVE_MAPPER, ctypes.byref(wfx), 0, 0, 0) != 0:
                log.warning("Audio keep-alive: waveOutOpen failed")
                return

            # 1-second stereo 16-bit PCM buffer of pure digital silence (0x00)
            # Keeps Windows WASAPI + USB Audio stream permanently open with ZERO audible noise
            raw = bytearray(sr * 4)
            buf = ctypes.create_string_buffer(bytes(raw), len(raw))
            hdr = _WAVEHDR(
                lpData=ctypes.cast(buf, ctypes.c_char_p),
                dwBufferLength=len(raw),
                dwFlags=0,
                dwLoops=0xFFFFFFFF,
            )
            if winmm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
                winmm.waveOutClose(hwo)
                log.warning("Audio keep-alive: waveOutPrepareHeader failed")
                return
            hdr.dwFlags |= WHDR_BEGINLOOP | WHDR_ENDLOOP
            if winmm.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
                winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                winmm.waveOutClose(hwo)
                log.warning("Audio keep-alive: waveOutWrite failed")
                return
            _ka_state["hwo"] = hwo
            _ka_state["hdr"] = hdr
            _ka_state["buf"] = buf
            log.info("Audio keep-alive active (pure digital silence 44.1 kHz)")
        except Exception as ex:
            log.warning("Audio keep-alive error: %s", ex)


def stop_audio_keepalive() -> None:
    with _ka_lock:
        hwo = _ka_state["hwo"]
        hdr = _ka_state["hdr"]
        if hwo is None:
            return
        try:
            winmm = ctypes.windll.winmm
            winmm.waveOutReset(hwo)
            if hdr is not None:
                winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
            winmm.waveOutClose(hwo)
        except Exception:
            pass
        _ka_state["hwo"] = None
        _ka_state["hdr"] = None
        _ka_state["buf"] = None


def get_audio_state():
    try:
        CoInitialize()
        dev = AudioUtilities.GetSpeakers()
        # Re-open audio keep-alive automatically if default Windows output device changed
        try:
            cur_dev_id = getattr(dev, "id", None)
            if cur_dev_id and _ka_state.get("dev_id") is None:
                _ka_state["dev_id"] = cur_dev_id
            elif cur_dev_id and _ka_state.get("dev_id") != cur_dev_id:
                _ka_state["dev_id"] = cur_dev_id
                if _cfg.get("audio_keepalive", True):
                    stop_audio_keepalive()
                    start_audio_keepalive()
        except Exception:
            pass
        ep = dev.EndpointVolume
        vol = round(ep.GetMasterVolumeLevelScalar() * 100)
        muted = bool(ep.GetMute())
        playing = False
        try:
            my_pid = os.getpid()
            for sess in AudioUtilities.GetAllSessions():
                if sess.State == 1:
                    if sess.Process and sess.Process.pid == my_pid:
                        continue
                    playing = True
                    break
        except Exception:
            pass
        _state["volume"] = vol
        _state["muted"] = muted
        _state["playing"] = playing
        return vol, muted, playing
    except Exception as ex:
        log.warning("Audio read error: %s", ex)
        return None, None, False


def set_volume(pct: int) -> None:
    try:
        CoInitialize()
        pct = max(0, min(100, int(round(float(pct)))))
        dev = AudioUtilities.GetSpeakers()
        dev.EndpointVolume.SetMasterVolumeLevelScalar(pct / 100.0, None)
        _state["volume"] = pct
        if _mqtt_client and _state["mqtt_connected"]:
            _mqtt_client.publish(f"{PREFIX}/volume", str(pct), retain=True)
    except Exception as ex:
        log.error("Set volume error: %s", ex)


def set_mute(mute: bool) -> None:
    try:
        CoInitialize()
        dev = AudioUtilities.GetSpeakers()
        dev.EndpointVolume.SetMute(1 if mute else 0, None)
        _state["muted"] = bool(mute)
        if _mqtt_client and _state["mqtt_connected"]:
            _mqtt_client.publish(f"{PREFIX}/mute", "ON" if mute else "OFF", retain=True)
    except Exception as ex:
        log.error("Set mute error: %s", ex)


def _find_monitor_indices():
    """Classify displays by hardware method (WMI = internal laptop, VCP = external DDC/CI including USB-C)."""
    try:
        infos = sbc.list_monitors_info(allow_duplicates=True)
    except Exception:
        try:
            infos = sbc.list_monitors_info()
        except Exception:
            infos = []
    laptop_mon = None
    ext_mons = []
    for m in infos:
        meth = m.get("method")
        meth_name = getattr(meth, "__name__", str(meth)).lower()
        entry = {
            "index": m.get("index", 0),
            "method": meth_name,
            "name": (m.get("name") or "Monitor")[:24],
        }
        if "wmi" in meth_name:
            if laptop_mon is None:
                laptop_mon = entry
        else:
            ext_mons.append(entry)
    ext_name = ext_mons[0]["name"] if ext_mons else "Monitor zew."
    return laptop_mon, ext_mons, ext_name, infos


_vcp_backoff_until: dict[str, float] = {}
_last_bri_poll_ts = 0.0
_last_winlink_bri_set_ts = 0.0


def set_sync_laptop_keys(enabled: bool) -> None:
    _cfg["sync_laptop_keys"] = bool(enabled)
    try:
        disk_cfg = load_config()
        disk_cfg["sync_laptop_keys"] = bool(enabled)
        CONFIG_PATH.write_text(json.dumps(disk_cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as ex:
        log.error("Save sync_laptop_keys error: %s", ex)
    log.info("Sync laptop Fn brightness keys %s", "ON" if enabled else "OFF")


def toggle_sync_laptop_keys() -> None:
    set_sync_laptop_keys(not bool(_cfg.get("sync_laptop_keys", True)))


def _laptop_key_sync_worker() -> None:
    """Fast WMI-only watcher (<3ms): when laptop Fn brightness keys change internal screen,
    proportionally adjust external monitor(s) while preserving any per-monitor slider offset."""
    last_wmi = None
    while not _stop_event.is_set():
        _stop_event.wait(0.4)
        if _stop_event.is_set():
            break
        if not bool(_cfg.get("sync_laptop_keys", True)):
            last_wmi = None
            continue
        if not (_state["has_laptop"] and _state["has_ext"]):
            last_wmi = None
            continue
        # Ignore our own brightness writes for 1.5s
        if (time.monotonic() - _last_winlink_bri_set_ts) < 1.5:
            last_wmi = _state["bri_laptop"]
            continue
        try:
            v = sbc.get_brightness(display=0, method="wmi")
            cur_wmi = int(v[0] if isinstance(v, list) else v)
        except Exception:
            continue
        if last_wmi is None:
            last_wmi = cur_wmi
            continue
        if cur_wmi != last_wmi:
            # Coalesce rapid Fn key holds (120ms)
            time.sleep(0.12)
            try:
                v2 = sbc.get_brightness(display=0, method="wmi")
                cur_wmi = int(v2[0] if isinstance(v2, list) else v2)
            except Exception:
                pass
            if (time.monotonic() - _last_winlink_bri_set_ts) < 1.5:
                last_wmi = cur_wmi
                continue
            delta = cur_wmi - last_wmi
            last_wmi = cur_wmi
            if delta == 0:
                continue
            if _state["auto_brightness"]:
                _state["auto_brightness"] = False
                _state["auto_paused"] = True
                if _mqtt_client and _state["mqtt_connected"]:
                    _mqtt_client.publish(f"{PREFIX}/auto_brightness", "OFF", retain=True)
                log.info("Laptop Fn brightness key (%+d%% -> %d%%) paused auto-brightness", delta, cur_wmi)
            cal = get_brightness_calibration()
            new_ext = max(cal["ext_min"], min(cal["ext_max"], int(round(_state["bri_ext"] + delta * cal["ext_multiplier"]))))
            with _brightness_lock:
                globals()["_last_winlink_bri_set_ts"] = time.monotonic()
                _, ext_mons, ext_name, infos = _find_monitor_indices()
                _state["has_ext"] = len(ext_mons) > 0
                _state["ext_name"] = ext_name
                _state["monitors"] = len(infos)
                _state["bri_laptop"] = cur_wmi
                _state["bri_all"] = cur_wmi
                ext_ok = False
                for m in ext_mons:
                    if _set_mon_bri(m, new_ext):
                        ext_ok = True
                if ext_ok:
                    _state["bri_ext"] = new_ext
            update_tray_icon()
            if _mqtt_client and _state["mqtt_connected"]:
                _mqtt_client.publish(f"{PREFIX}/brightness", str(_state["bri_all"]), retain=True)
                _mqtt_client.publish(f"{PREFIX}/brightness_laptop", str(_state["bri_laptop"]), retain=True)
                if _state["has_ext"]:
                    _mqtt_client.publish(f"{PREFIX}/brightness_lg", str(_state["bri_ext"]), retain=True)
            log.info("Synced external monitor with laptop Fn keys: laptop=%d%% (delta %+d%%) -> ext=%d%%", cur_wmi, delta, new_ext)


def _mon_key(mon: dict) -> str:
    return f"{mon.get('method')}:{mon.get('index')}:{mon.get('name')}"


def _read_mon_bri(mon: dict, allow_backoff: bool = True):
    is_vcp = "vcp" in str(mon.get("method", "")).lower()
    mkey = _mon_key(mon)
    if is_vcp and allow_backoff and time.monotonic() < _vcp_backoff_until.get(mkey, 0.0):
        return None
    try:
        if is_vcp:
            v = sbc.windows.VCP.get_brightness(display=mon["index"], max_tries=4)
        else:
            v = sbc.get_brightness(display=mon["index"], method=mon["method"])
        val = int(v[0] if isinstance(v, list) else v)
        if is_vcp:
            _vcp_backoff_until.pop(mkey, None)
        return val
    except Exception:
        if is_vcp:
            _vcp_backoff_until[mkey] = time.monotonic() + 60.0
        return None


def _set_mon_bri(mon: dict, pct: int) -> bool:
    is_vcp = "vcp" in str(mon.get("method", "")).lower()
    mkey = _mon_key(mon)
    try:
        if is_vcp:
            sbc.windows.VCP.set_brightness(pct, display=mon["index"], max_tries=4)
            _vcp_backoff_until.pop(mkey, None)
        else:
            sbc.set_brightness(pct, display=mon["index"], method=mon["method"])
        return True
    except Exception as ex:
        if is_vcp:
            _vcp_backoff_until[mkey] = time.monotonic() + 30.0
        log.warning("Set brightness failed for %s (%s): %s", mon.get("name"), mon.get("method"), ex)
        return False


def get_brightness_calibration(cfg: dict | None = None) -> dict:
    """Return sanitized 2-monitor brightness calibration parameters."""
    c = cfg if cfg is not None else _cfg
    try:
        ext_offset = max(-100, min(100, int(round(float(c.get("bri_ext_offset", 0))))))
    except Exception:
        ext_offset = 0
    try:
        ext_mult = max(0.1, min(3.0, float(c.get("bri_ext_multiplier", 1.0))))
    except Exception:
        ext_mult = 1.0
    try:
        ext_min = max(0, min(100, int(round(float(c.get("bri_ext_min", 0))))))
    except Exception:
        ext_min = 0
    try:
        ext_max = max(0, min(100, int(round(float(c.get("bri_ext_max", 100))))))
    except Exception:
        ext_max = 100
    if ext_min > ext_max:
        ext_min, ext_max = ext_max, ext_min
    try:
        lap_min = max(0, min(100, int(round(float(c.get("bri_laptop_min", 0))))))
    except Exception:
        lap_min = 0
    try:
        lap_max = max(0, min(100, int(round(float(c.get("bri_laptop_max", 100))))))
    except Exception:
        lap_max = 100
    if lap_min > lap_max:
        lap_min, lap_max = lap_max, lap_min
    try:
        sys_min = max(0, min(100, int(round(float(c.get("bri_sys_min", 0))))))
    except Exception:
        sys_min = 0
    try:
        sys_max = max(0, min(100, int(round(float(c.get("bri_sys_max", 100))))))
    except Exception:
        sys_max = 100
    if sys_min > sys_max:
        sys_min, sys_max = sys_max, sys_min
    return {
        "ext_offset": ext_offset,
        "ext_multiplier": round(ext_mult, 3),
        "ext_min": ext_min,
        "ext_max": ext_max,
        "laptop_min": lap_min,
        "laptop_max": lap_max,
        "sys_min": sys_min,
        "sys_max": sys_max,
    }


def is_brightness_calibration_active(cal: dict | None = None) -> bool:
    c = cal if cal is not None else get_brightness_calibration()
    return not (
        c["ext_offset"] == 0
        and abs(c["ext_multiplier"] - 1.0) < 1e-6
        and c["ext_min"] == 0
        and c["ext_max"] == 100
        and c["laptop_min"] == 0
        and c["laptop_max"] == 100
        and c["sys_min"] == 0
        and c["sys_max"] == 100
    )


def map_brightness(master_pct: int, cal: dict | None = None) -> tuple[int, int]:
    """Map master brightness (0-100) to (laptop_pct, ext_pct) using offset, multiplier & min/max."""
    c = cal if cal is not None else get_brightness_calibration()
    m = max(0, min(100, int(round(float(master_pct)))))
    lap = max(c["laptop_min"], min(c["laptop_max"], m))
    raw_ext = round(m * c["ext_multiplier"] + c["ext_offset"])
    ext = max(c["ext_min"], min(c["ext_max"], int(raw_ext)))
    return lap, ext


def save_brightness_calibration(cal: dict) -> dict:
    """Persist brightness calibration into config.json, update live _cfg and publish sys min/max to MQTT."""
    cur = get_brightness_calibration()
    clean = get_brightness_calibration({
        "bri_ext_offset": cal.get("ext_offset", cur["ext_offset"]),
        "bri_ext_multiplier": cal.get("ext_multiplier", cur["ext_multiplier"]),
        "bri_ext_min": cal.get("ext_min", cur["ext_min"]),
        "bri_ext_max": cal.get("ext_max", cur["ext_max"]),
        "bri_laptop_min": cal.get("laptop_min", cur["laptop_min"]),
        "bri_laptop_max": cal.get("laptop_max", cur["laptop_max"]),
        "bri_sys_min": cal.get("sys_min", cur["sys_min"]),
        "bri_sys_max": cal.get("sys_max", cur["sys_max"]),
    })
    updates = {
        "bri_ext_offset": clean["ext_offset"],
        "bri_ext_multiplier": clean["ext_multiplier"],
        "bri_ext_min": clean["ext_min"],
        "bri_ext_max": clean["ext_max"],
        "bri_laptop_min": clean["laptop_min"],
        "bri_laptop_max": clean["laptop_max"],
        "bri_sys_min": clean["sys_min"],
        "bri_sys_max": clean["sys_max"],
    }
    _cfg.update(updates)
    try:
        disk_cfg = load_config()
        disk_cfg.update(updates)
        CONFIG_PATH.write_text(json.dumps(disk_cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as ex:
        log.error("Save brightness calibration error: %s", ex)
    if _mqtt_client and _state["mqtt_connected"]:
        _mqtt_client.publish(f"{PREFIX}/bri_sys_min", str(clean["sys_min"]), retain=True)
        _mqtt_client.publish(f"{PREFIX}/bri_sys_max", str(clean["sys_max"]), retain=True)
    log.info("Brightness calibration updated: %s", clean)
    return clean


def read_brightness():
    with _brightness_lock:
        laptop_mon, ext_mons, ext_name, infos = _find_monitor_indices()
        _state["has_laptop"] = laptop_mon is not None
        _state["has_ext"] = len(ext_mons) > 0
        _state["ext_name"] = ext_name
        laptop_v = _read_mon_bri(laptop_mon) if laptop_mon is not None else None
        ext_vals = [v for v in (_read_mon_bri(m) for m in ext_mons) if v is not None]
        ext_v = round(sum(ext_vals) / len(ext_vals)) if ext_vals else None
        vals = [x for x in (laptop_v, ext_v) if x is not None]
        cal = get_brightness_calibration()
        if is_brightness_calibration_active(cal) and vals:
            exp_lap, exp_ext = map_brightness(_state["bri_all"], cal)
            lap_ok = laptop_v is None or abs(laptop_v - exp_lap) <= 1
            ext_ok = ext_v is None or abs(ext_v - exp_ext) <= 1
            if lap_ok and ext_ok:
                all_v = _state["bri_all"]
            elif laptop_v is not None and cal["laptop_min"] < laptop_v < cal["laptop_max"]:
                all_v = laptop_v
            elif ext_v is not None and cal["ext_min"] < ext_v < cal["ext_max"] and cal["ext_multiplier"] > 0:
                all_v = max(0, min(100, round((ext_v - cal["ext_offset"]) / cal["ext_multiplier"])))
            else:
                all_v = round(sum(vals) / len(vals))
        else:
            all_v = round(sum(vals) / len(vals)) if vals else _state["bri_all"]
        if laptop_v is not None:
            _state["bri_laptop"] = laptop_v
        if ext_v is not None:
            _state["bri_ext"] = ext_v
        if all_v is not None:
            _state["bri_all"] = all_v
        _state["monitors"] = len(infos)
        update_tray_icon()
        return all_v, laptop_v, ext_v, len(infos)


# ---------------------------------------------------------------------------
# Built-in Circadian Auto-Brightness (works both Online with HA & Offline!)
# ---------------------------------------------------------------------------
def compute_circadian_brightness() -> int:
    lt = time.localtime()
    h = lt.tm_hour + lt.tm_min / 60.0
    if h < 6.5 or h >= 23.0:
        return 4
    if h < 9.5:
        return round(4 + (h - 6.5) / 3.0 * 86)    # 06:30->09:30: 4% -> 90%
    if h < 17.0:
        return 90
    # 17:00->23:00: smooth ramp down 90% -> 4%
    return round(90 - (h - 17.0) / 6.0 * 86)


def set_auto_brightness(enabled: bool, manual_pause: bool = False) -> None:
    _state["auto_brightness"] = bool(enabled)
    if enabled:
        _state["auto_paused"] = False
        # Only apply built-in circadian curve when offline; when connected to HA, HA drives brightness!
        if not _state["mqtt_connected"]:
            target = compute_circadian_brightness()
            set_brightness_target("all", target, from_auto=True)
    else:
        _state["auto_paused"] = bool(manual_pause)
    try:
        cfg = load_config()
        cfg["auto_brightness"] = bool(enabled)
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    if _mqtt_client and _state["mqtt_connected"]:
        _mqtt_client.publish(f"{PREFIX}/auto_brightness", "ON" if enabled else "OFF", retain=True)
    update_tray_icon()
    log.info("Auto-brightness %s (paused=%s)", "ON" if enabled else "OFF", _state["auto_paused"])


def toggle_auto_brightness() -> None:
    new_val = not _state["auto_brightness"]
    set_auto_brightness(new_val, manual_pause=False)
    if new_val:
        set_lg32_sync(True)


def set_lg32_sync(enabled: bool) -> None:
    _state["lg32_sync"] = bool(enabled)
    if _mqtt_client and _state["mqtt_connected"]:
        _mqtt_client.publish(f"{PREFIX}/lg32_sync", "ON" if enabled else "OFF", retain=True)
    update_tray_icon()
    log.info("LG32 sync %s", "ON" if enabled else "OFF")


def toggle_lg32_sync() -> None:
    set_lg32_sync(not _state["lg32_sync"])


def set_brightness_target(target: str, pct: int, from_auto: bool = False) -> None:
    pct = max(0, min(100, int(round(float(pct)))))
    if from_auto and target == "all":
        cal = get_brightness_calibration()
        pct = max(cal["sys_min"], min(cal["sys_max"], pct))
    if not from_auto and _state["auto_brightness"]:
        # Manual brightness change pauses auto-brightness while PC stays online
        _state["auto_brightness"] = False
        _state["auto_paused"] = True
        if _mqtt_client and _state["mqtt_connected"]:
            _mqtt_client.publish(f"{PREFIX}/auto_brightness", "OFF", retain=True)
        log.info("Manual brightness change (%s%%) paused auto-brightness", pct)
    with _brightness_lock:
        globals()["_last_winlink_bri_set_ts"] = time.monotonic()
        laptop_mon, ext_mons, ext_name, infos = _find_monitor_indices()
        _state["has_laptop"] = laptop_mon is not None
        _state["has_ext"] = len(ext_mons) > 0
        _state["ext_name"] = ext_name
        _state["monitors"] = len(infos)
        try:
            if target == "all":
                lap_pct, ext_pct = map_brightness(pct)
                if laptop_mon is not None and _set_mon_bri(laptop_mon, lap_pct):
                    _state["bri_laptop"] = lap_pct
                ext_ok = False
                for m in ext_mons:
                    if _set_mon_bri(m, ext_pct):
                        ext_ok = True
                if ext_ok:
                    _state["bri_ext"] = ext_pct
                _state["bri_all"] = pct
            elif target == "laptop" and laptop_mon is not None:
                if _set_mon_bri(laptop_mon, pct):
                    _state["bri_laptop"] = pct
                    _state["bri_all"] = round((_state["bri_laptop"] + _state["bri_ext"]) / 2) if _state["has_ext"] else pct
            elif target in ("lg", "ext") and ext_mons:
                ext_ok = False
                for m in ext_mons:
                    if _set_mon_bri(m, pct):
                        ext_ok = True
                if ext_ok:
                    _state["bri_ext"] = pct
                    _state["bri_all"] = round((_state["bri_laptop"] + _state["bri_ext"]) / 2) if _state["has_laptop"] else pct
        except Exception as ex:
            log.error("Set brightness (%s=%s) error: %s", target, pct, ex)
    update_tray_icon()
    if _mqtt_client and _state["mqtt_connected"]:
        _mqtt_client.publish(f"{PREFIX}/brightness", str(_state["bri_all"]), retain=True)
        if _state["has_laptop"]:
            _mqtt_client.publish(f"{PREFIX}/brightness_laptop", str(_state["bri_laptop"]), retain=True)
        if _state["has_ext"]:
            _mqtt_client.publish(f"{PREFIX}/brightness_lg", str(_state["bri_ext"]), retain=True)


def get_active_window() -> str:
    try:
        hwnd = win32gui.GetForegroundWindow()
        title = win32gui.GetWindowText(hwnd) if hwnd else ""
        return (title.strip()[:250]) or "Pulpit"
    except Exception:
        return "Nieznane"


# ---------------------------------------------------------------------------
# Dynamic System Tray Icon (brightness + Auto 'A' + Synchro 'S' + Offline dot!)
# ---------------------------------------------------------------------------
def make_tray_image(val: int, connected: bool, auto_on: bool = False, lg32_sync: bool = False) -> Image.Image:
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    bg = (22, 22, 24, 255) if connected else (52, 20, 22, 255)
    if not connected:
        ring = (255, 69, 58, 255)      # Apple Red
    elif auto_on:
        ring = (48, 209, 88, 255)      # Apple Green
    elif lg32_sync:
        ring = (10, 132, 255, 255)     # Apple Blue
    else:
        ring = (255, 159, 10, 255)     # Apple Amber
    draw.rounded_rectangle([2, 2, size - 3, size - 3], radius=16, fill=bg, outline=ring, width=4)

    text = str(max(0, min(100, int(val))))
    font_size = 24 if len(text) == 3 else 32
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/segoeuib.ttf", font_size)
    except Exception:
        font = ImageFont.load_default()
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    tx = (size - tw) // 2 - bbox[0]
    ty = (size - th) // 2 - bbox[1] + (6 if (auto_on or lg32_sync) else 0)
    draw.text((tx, ty), text, fill=(245, 245, 247, 255), font=font)

    # Top-left minimalist lightbulb icon for Ambient Sync (lit gold when ON, dim gray when OFF)
    bulb_fill = (255, 214, 10, 255) if lg32_sync else (72, 72, 74, 255)
    bulb_outline = (22, 22, 24, 255) if lg32_sync else (142, 142, 147, 255)
    base_fill = (210, 210, 215, 255) if lg32_sync else (99, 99, 102, 255)
    # Dark backing halo so bulb stands out cleanly over the border
    draw.ellipse([0, 0, 24, 24], fill=(22, 22, 24, 240))
    # Bulb glass dome
    draw.ellipse([4, 2, 20, 17], fill=bulb_fill, outline=bulb_outline, width=2)
    # Bulb neck & screw base
    draw.rectangle([8, 16, 16, 20], fill=bulb_fill)
    draw.rounded_rectangle([8, 19, 16, 24], radius=2, fill=base_fill)
    if lg32_sync:
        # Subtle bright filament highlight when lit
        draw.ellipse([9, 6, 15, 12], fill=(255, 248, 200, 255))

    # Top-right Apple Green status dot when Auto-Brightness is active (crisp even at 16x16!)
    if auto_on:
        dot_c = (48, 209, 88, 255) if connected else (100, 210, 255, 255)
        draw.ellipse([size - 24, 1, size - 2, 23], fill=dot_c, outline=(22, 22, 24, 255), width=3)

    # Bottom-right Apple Red dot when Offline from Home Assistant
    if not connected:
        draw.ellipse([size - 20, size - 20, size - 2, size - 2], fill=(255, 69, 58, 255), outline=(22, 22, 24, 255), width=3)

    return img


def update_tray_icon():
    global _tray_icon
    if _tray_icon is None or not getattr(_tray_icon, "visible", False):
        return
    try:
        cal_active = is_brightness_calibration_active()
        bri = _state["bri_all"] if (cal_active or not _state["has_ext"]) else _state["bri_ext"]
        _tray_icon.icon = make_tray_image(bri, _state["mqtt_connected"], _state["auto_brightness"], _state["lg32_sync"])
        ha_str = "Online" if _state["mqtt_connected"] else "OFFLINE"
        auto_str = "A:WL" if _state["auto_brightness"] else "A:WYL"
        sync_str = "S:WL" if _state["lg32_sync"] else "S:WYL"
        if _state["has_laptop"] and _state["has_ext"] and cal_active:
            bri_str = f"J:{bri}% (L:{_state['bri_laptop']}% Z:{_state['bri_ext']}%)"
        else:
            bri_str = f"Jasn:{bri}%"
        tip = (
            f"WinLink ({ha_str} | {auto_str} {sync_str}) | {bri_str} Glos:{_state['volume']}% | "
            f"CPU:{_state['cpu']:.0f}% RAM:{_state['ram']:.0f}% GPU:{_state['gpu']:.0f}%"
        )
        _tray_icon.title = tip[:124]
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Mouse Wheel over System Tray Icon -> Smooth Brightness Control (+/- 5%)
# Uses WM_MOUSEMOVE notifications on the tray icon itself (100% DPI/Win11 safe)
# ---------------------------------------------------------------------------
class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


_scroll_lock = threading.Lock()
_scroll_pending = {"val": None}
_scroll_event = threading.Event()
_hover_state = {"ts": 0.0, "x": -9999, "y": -9999}
_hook_proc_ref = None


def _patch_tray_hover_tracking(icon):
    """Use fixed tray icon ID (so Windows 11 remembers taskbar pin!) and track hover for scroll."""
    from pystray._util import win32 as _pystray_win32
    WM_MOUSEMOVE = 0x0200
    FIXED_TRAY_ID = 1001

    def _fixed_message(code, flags, **kwargs):
        _pystray_win32.Shell_NotifyIcon(code, _pystray_win32.NOTIFYICONDATAW(
            cbSize=ctypes.sizeof(_pystray_win32.NOTIFYICONDATAW),
            hWnd=icon._hwnd,
            hID=FIXED_TRAY_ID,
            uFlags=flags,
            **kwargs))

    icon._message = _fixed_message

    orig_on_notify = icon._on_notify
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    click_state = {"last_up": 0.0, "timer": None, "ignore_next_up": False}

    def _wrapped_on_notify(wparam, lparam):
        if lparam == WM_MOUSEMOVE:
            pt = wt.POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                _hover_state["ts"] = time.monotonic()
                _hover_state["x"] = pt.x
                _hover_state["y"] = pt.y
            return 0
        if lparam == WM_LBUTTONDBLCLK:
            if click_state["timer"] is not None:
                click_state["timer"].cancel()
                click_state["timer"] = None
            click_state["last_up"] = 0.0
            click_state["ignore_next_up"] = True
            threading.Thread(target=toggle_auto_brightness, daemon=True).start()
            return 0
        if lparam == WM_LBUTTONUP:
            if click_state["ignore_next_up"]:
                click_state["ignore_next_up"] = False
                return 0
            now = time.monotonic()
            if (now - click_state["last_up"]) < 0.35:
                if click_state["timer"] is not None:
                    click_state["timer"].cancel()
                    click_state["timer"] = None
                click_state["last_up"] = 0.0
                threading.Thread(target=toggle_auto_brightness, daemon=True).start()
            else:
                click_state["last_up"] = now
                t = threading.Timer(0.32, open_slider_popup)
                t.daemon = True
                click_state["timer"] = t
                t.start()
            return 0
        return orig_on_notify(wparam, lparam)

    icon._on_notify = _wrapped_on_notify
    if hasattr(icon, "_message_handlers"):
        icon._message_handlers[_pystray_win32.WM_NOTIFY] = _wrapped_on_notify


def _scroll_brightness_worker():
    while not _stop_event.is_set():
        if not _scroll_event.wait(0.5):
            continue
        _scroll_event.clear()
        time.sleep(0.06)  # Coalesce rapid wheel notches
        with _scroll_lock:
            val = _scroll_pending["val"]
            _scroll_pending["val"] = None
        if val is not None:
            set_brightness_target("all", val)


def _start_tray_scroll_hook():
    global _hook_proc_ref
    WH_MOUSE_LL = 14
    WM_MOUSEWHEEL = 0x020A

    user32 = ctypes.windll.user32
    HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
    user32.SetWindowsHookExW.restype = wt.HHOOK
    user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
    user32.CallNextHookEx.restype = ctypes.c_ssize_t
    user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]

    def _on_mouse(nCode, wParam, lParam):
        if nCode >= 0 and wParam == WM_MOUSEWHEEL and _tray_icon is not None and getattr(_tray_icon, "visible", False):
            try:
                now = time.monotonic()
                if (now - _hover_state["ts"]) < 3.0:
                    pt = wt.POINT()
                    if user32.GetCursorPos(ctypes.byref(pt)):
                        if abs(pt.x - _hover_state["x"]) <= 40 and abs(pt.y - _hover_state["y"]) <= 40:
                            _hover_state["ts"] = now  # Keep hover alive while scrolling
                            ms = ctypes.cast(lParam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                            delta = ctypes.c_short((ms.mouseData >> 16) & 0xFFFF).value
                            step = 5 if delta > 0 else -5
                            with _scroll_lock:
                                cur = _scroll_pending["val"] if _scroll_pending["val"] is not None else _state["bri_all"]
                                nxt = max(0, min(100, cur + step))
                                _scroll_pending["val"] = nxt
                                _state["bri_all"] = nxt
                                lap_v, ext_v = map_brightness(nxt)
                                if _state["has_ext"]:
                                    _state["bri_ext"] = ext_v
                                if _state["has_laptop"]:
                                    _state["bri_laptop"] = lap_v
                            _scroll_event.set()
                            threading.Thread(target=update_tray_icon, daemon=True).start()
                            return 1  # Consume wheel event over tray icon
            except Exception:
                pass
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    def _hook_thread():
        global _hook_proc_ref
        _hook_proc_ref = HOOKPROC(_on_mouse)
        hhook = user32.SetWindowsHookExW(WH_MOUSE_LL, _hook_proc_ref, None, 0)
        if not hhook:
            log.warning("Tray scroll hook failed to install")
            return
        log.info("Tray scroll-wheel brightness hook active (hover-tracked)")
        msg = wt.MSG()
        while not _stop_event.is_set() and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        user32.UnhookWindowsHookEx(hhook)

    threading.Thread(target=_scroll_brightness_worker, daemon=True).start()
    threading.Thread(target=_hook_thread, daemon=True).start()


# ---------------------------------------------------------------------------
# Dedicated Single-Thread Tkinter UI Loop (prevents tcl86t.dll thread crashes!)
# ---------------------------------------------------------------------------
def _start_ui_thread():
    def _ui_loop():
        global _tk_root
        _tk_root = tk.Tk()
        _tk_root.withdraw()

        def _drain():
            try:
                if TRIGGER_PATH.exists():
                    try:
                        TRIGGER_PATH.unlink()
                    except Exception:
                        pass
                    _show_slider_popup_on_ui()
                while True:
                    action = _ui_queue.get_nowait()
                    if action == "popup":
                        _show_slider_popup_on_ui()
                    elif action == "settings":
                        _show_settings_window_on_ui()
                    elif action == "quit":
                        _tk_root.destroy()
                        return
            except queue.Empty:
                pass
            except Exception as ex:
                log.error("UI action error: %s", ex)
            if not _stop_event.is_set():
                _tk_root.after(80, _drain)
            else:
                try:
                    _tk_root.destroy()
                except Exception:
                    pass

        _tk_root.after(60, _drain)
        _tk_root.mainloop()

    threading.Thread(target=_ui_loop, daemon=True, name="WinLinkUI").start()


def open_slider_popup():
    _ui_queue.put("popup")


def open_settings_window():
    _ui_queue.put("settings")


# ---------------------------------------------------------------------------
# Apple Control Center Design System (Obsidian Material, 1:1 Pill Sliders)
# Inspired by Apple WWDC Designing Fluid Interfaces (immediate response,
# direct 1:1 manipulation, grouped hierarchy, crisp SF-style dark palette)
# ---------------------------------------------------------------------------
APPLE_BG = "#141416"
APPLE_CARD = "#1E1E21"
APPLE_ELEV = "#28282C"
APPLE_HOVER = "#343439"
APPLE_PRESS = "#3E3E44"
APPLE_BORDER = "#2C2C2E"
APPLE_TEXT = "#F5F5F7"
APPLE_SUB = "#98989D"
APPLE_BLUE = "#0A84FF"
APPLE_GREEN = "#30D158"
APPLE_AMBER = "#FF9F0A"
APPLE_CYAN = "#64D2FF"
APPLE_RED = "#FF453A"


class ApplePillSlider(tk.Canvas):
    """macOS Control Center-style 1:1 direct-manipulation pill slider."""

    def __init__(self, parent, value=50, accent=APPLE_AMBER, bg=APPLE_CARD, height=26, on_change=None):
        super().__init__(parent, height=height, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self._val = max(0, min(100, int(round(float(value)))))
        self._accent = accent
        self._on_change = on_change
        self._h = height
        self._dragging = False
        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)

    def get(self) -> int:
        return self._val

    def set(self, val: float) -> None:
        nv = max(0, min(100, int(round(float(val)))))
        if nv != self._val:
            self._val = nv
            self._redraw()

    def _x_to_val(self, x: float) -> int:
        w = max(1, self.winfo_width())
        r = self._h / 2.0
        span = max(1.0, w - 2 * r)
        pct = (x - r) / span * 100.0
        return max(0, min(100, int(round(pct))))

    def _on_press(self, event):
        self._dragging = True
        self._update_from_x(event.x)

    def _on_drag(self, event):
        if self._dragging:
            self._update_from_x(event.x)

    def _on_release(self, _event):
        self._dragging = False
        self._redraw()

    def _update_from_x(self, x: float):
        nv = self._x_to_val(x)
        if nv != self._val:
            self._val = nv
            self._redraw()
            if self._on_change:
                self._on_change(nv)
        else:
            self._redraw()

    def _draw_pill(self, x1, y1, x2, y2, fill, outline=""):
        r = (y2 - y1) / 2.0
        if x2 - x1 < 2 * r:
            x2 = x1 + 2 * r
        self.create_oval(x1, y1, x1 + 2 * r, y2, fill=fill, outline=outline)
        self.create_oval(x2 - 2 * r, y1, x2, y2, fill=fill, outline=outline)
        self.create_rectangle(x1 + r, y1, x2 - r, y2, fill=fill, outline="")

    def _redraw(self):
        self.delete("all")
        w = self.winfo_width()
        if w < 20:
            return
        h = self._h
        r = h / 2.0
        # Track pill
        self._draw_pill(0, 1, w - 1, h - 1, fill=APPLE_ELEV)
        # Filled portion
        span = max(1.0, w - h)
        cx = r + (self._val / 100.0) * span
        self._draw_pill(0, 1, max(h, cx + r), h - 1, fill=self._accent)
        # Crisp white thumb (slightly expanded on pointer-down for immediate tactile feedback)
        pad = 2 if self._dragging else 3
        self.create_oval(cx - (r - pad), pad, cx + (r - pad), h - pad, fill="#FFFFFF", outline="")


def _make_apple_btn(parent, text, command, bg=APPLE_ELEV, hover_bg=APPLE_HOVER, press_bg=APPLE_PRESS, fg=APPLE_TEXT, font=("Segoe UI", 9, "bold"), padx=10, pady=6):
    """Button with immediate pointer-down visual response (zero click-release lag)."""
    lbl = tk.Label(parent, text=text, bg=bg, fg=fg, font=font, padx=padx, pady=pady, cursor="hand2")
    state = {"bg": bg, "hover": hover_bg, "press": press_bg, "inside": False}

    def set_colors(new_bg, new_hover=None, new_press=None, new_fg=None):
        state["bg"] = new_bg
        if new_hover:
            state["hover"] = new_hover
        if new_press:
            state["press"] = new_press
        lbl.config(bg=state["hover"] if state["inside"] else state["bg"])
        if new_fg is not None:
            lbl.config(fg=new_fg)

    def on_enter(_e):
        state["inside"] = True
        lbl.config(bg=state["hover"])

    def on_leave(_e):
        state["inside"] = False
        lbl.config(bg=state["bg"])

    def on_press(_e):
        lbl.config(bg=state["press"])

    def on_release(_e):
        lbl.config(bg=state["hover"] if state["inside"] else state["bg"])
        if state["inside"] and command:
            command()

    lbl.bind("<Enter>", on_enter)
    lbl.bind("<Leave>", on_leave)
    lbl.bind("<ButtonPress-1>", on_press)
    lbl.bind("<ButtonRelease-1>", on_release)
    lbl._set_colors = set_colors
    return lbl


def _show_slider_popup_on_ui():
    global _popup_root
    if _popup_root is not None:
        try:
            _popup_root.lift()
            _popup_root.focus_force()
            return
        except Exception:
            _popup_root = None

    root = tk.Toplevel(_tk_root)
    _popup_root = root
    root.title(f"WinLink — {HOSTNAME}")
    root.overrideredirect(True)
    root.configure(bg=APPLE_BG)
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", 0.0)
    except Exception:
        pass
    root.resizable(False, False)

    outer = tk.Frame(root, bg=APPLE_BG, highlightthickness=1, highlightbackground=APPLE_BORDER)
    outer.pack(fill="both", expand=True)

    # Header
    hdr = tk.Frame(outer, bg=APPLE_BG)
    hdr.pack(fill="x", padx=14, pady=(12, 8))
    title_col = tk.Frame(hdr, bg=APPLE_BG)
    title_col.pack(side="left")
    tk.Label(title_col, text=HOSTNAME, fg=APPLE_TEXT, bg=APPLE_BG, font=("Segoe UI Semibold", 11)).pack(anchor="w")
    status_var = tk.StringVar(master=root, value="● Home Assistant" if _state["mqtt_connected"] else "● Offline")
    status_lbl = tk.Label(
        title_col, textvariable=status_var,
        fg=APPLE_GREEN if _state["mqtt_connected"] else APPLE_RED,
        bg=APPLE_BG, font=("Segoe UI", 8, "bold"),
    )
    status_lbl.pack(anchor="w")
    _make_apple_btn(
        hdr, "⚙", open_settings_window, bg=APPLE_CARD, hover_bg=APPLE_HOVER, press_bg=APPLE_PRESS,
        fg=APPLE_TEXT, font=("Segoe UI", 11), padx=9, pady=4,
    ).pack(side="right")

    # Control Center Quick Toggle Tiles (Auto Brightness + LG32 Sync)
    trow = tk.Frame(outer, bg=APPLE_BG)
    trow.pack(fill="x", padx=14, pady=(0, 8))

    def _tile_style(active, accent):
        if active:
            return accent, accent, APPLE_PRESS, "#FFFFFF"
        return APPLE_CARD, APPLE_ELEV, APPLE_PRESS, APPLE_SUB

    def on_toggle_auto():
        nxt = not _state["auto_brightness"]
        _state["auto_brightness"] = nxt
        if nxt:
            _state["lg32_sync"] = True
        _sync_tiles()

        def _do():
            set_auto_brightness(nxt, manual_pause=False)
            if nxt:
                set_lg32_sync(True)

        threading.Thread(target=_do, daemon=True).start()

    def on_toggle_lg32():
        nxt = not _state["lg32_sync"]
        _state["lg32_sync"] = nxt
        _sync_tiles()
        threading.Thread(target=set_lg32_sync, args=(nxt,), daemon=True).start()

    auto_tile = _make_apple_btn(trow, "☀  Auto Jasność", on_toggle_auto, padx=10, pady=8, font=("Segoe UI Semibold", 9))
    auto_tile.pack(side="left", expand=True, fill="x", padx=(0, 4))
    sync_tile = _make_apple_btn(trow, "💡  Ambient", on_toggle_lg32, padx=10, pady=8, font=("Segoe UI Semibold", 9))
    sync_tile.pack(side="left", expand=True, fill="x", padx=(4, 0))

    def _sync_tiles():
        abg, ahov, aprs, afg = _tile_style(_state["auto_brightness"], APPLE_GREEN)
        auto_tile._set_colors(abg, ahov, aprs, afg)
        auto_tile.config(text="☀  Auto · WŁ" if _state["auto_brightness"] else "☀  Auto · WYŁ")
        sbg, shov, sprs, sfg = _tile_style(_state["lg32_sync"], APPLE_AMBER)
        sync_tile._set_colors(sbg, shov, sprs, sfg)
        sync_tile.config(text="💡  Ambient · WŁ" if _state["lg32_sync"] else "💡  Ambient · WYŁ")

    _sync_tiles()

    timers = {}
    last_user_edit = {"all": 0.0, "ext": 0.0, "laptop": 0.0, "vol": 0.0}
    syncing_ui = {"active": False}

    def set_slider_ui(sld, lbl, val):
        if sld is None or lbl is None:
            return
        iv = max(0, min(100, int(round(val))))
        syncing_ui["active"] = True
        try:
            sld.set(iv)
            lbl.set(f"{iv}%")
        finally:
            syncing_ui["active"] = False

    def make_card(parent, title=None):
        card = tk.Frame(parent, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
        card.pack(fill="x", padx=14, pady=(0, 8))
        if title:
            tk.Label(card, text=title, fg=APPLE_SUB, bg=APPLE_CARD, font=("Segoe UI Semibold", 8)).pack(anchor="w", padx=12, pady=(8, 2))
        return card

    def add_slider(card, key, label_text, init_val, accent, on_commit, on_live=None):
        row = tk.Frame(card, bg=APPLE_CARD)
        row.pack(fill="x", padx=12, pady=(4, 6))
        top = tk.Frame(row, bg=APPLE_CARD)
        top.pack(fill="x", pady=(0, 3))
        tk.Label(top, text=label_text, fg=APPLE_TEXT, bg=APPLE_CARD, font=("Segoe UI", 9)).pack(side="left")
        val_var = tk.StringVar(master=root, value=f"{init_val}%")
        tk.Label(top, textvariable=val_var, fg=APPLE_SUB, bg=APPLE_CARD, font=("Segoe UI Semibold", 9)).pack(side="right")

        def _changed(iv):
            if syncing_ui["active"]:
                return
            val_var.set(f"{iv}%")
            last_user_edit[key] = time.monotonic()
            if on_live:
                on_live(iv)
            if key in timers:
                root.after_cancel(timers[key])
            timers[key] = root.after(
                80, lambda val=iv: threading.Thread(target=on_commit, args=(val,), daemon=True).start()
            )

        sld = ApplePillSlider(row, value=init_val, accent=accent, bg=APPLE_CARD, height=24, on_change=_changed)
        sld.pack(fill="x")
        return sld, val_var

    # Display Card
    disp_card = make_card(outer, "EKRANY")
    s_ext = l_ext = s_lap = l_lap = None

    def on_all_live(iv):
        now = time.monotonic()
        last_user_edit["ext"] = now
        last_user_edit["laptop"] = now
        lap_v, ext_v = map_brightness(iv)
        set_slider_ui(s_ext, l_ext, ext_v)
        set_slider_ui(s_lap, l_lap, lap_v)

    def on_sub_live(_iv):
        last_user_edit["all"] = time.monotonic()
        vals = []
        if s_ext is not None:
            vals.append(s_ext.get())
        if s_lap is not None:
            vals.append(s_lap.get())
        if vals:
            set_slider_ui(s_all, l_all, round(sum(vals) / len(vals)))

    s_all, l_all = add_slider(disp_card, "all", "Wszystkie", _state["bri_all"], APPLE_AMBER, lambda v: set_brightness_target("all", v), on_live=on_all_live)
    if _state["has_ext"]:
        s_ext, l_ext = add_slider(disp_card, "ext", _state["ext_name"], _state["bri_ext"], "#FFB340", lambda v: set_brightness_target("ext", v), on_live=on_sub_live)
    if _state["has_laptop"]:
        s_lap, l_lap = add_slider(disp_card, "laptop", "Ekran laptopa", _state["bri_laptop"], "#FFD60A", lambda v: set_brightness_target("laptop", v), on_live=on_sub_live)

    # Segmented Brightness Presets inside Display Card
    prow = tk.Frame(disp_card, bg=APPLE_CARD)
    prow.pack(fill="x", padx=12, pady=(2, 10))

    def preset(val):
        now = time.monotonic()
        last_user_edit["all"] = now
        last_user_edit["ext"] = now
        last_user_edit["laptop"] = now
        lap_v, ext_v = map_brightness(val)
        set_slider_ui(s_all, l_all, val)
        set_slider_ui(s_ext, l_ext, ext_v)
        set_slider_ui(s_lap, l_lap, lap_v)
        threading.Thread(target=set_brightness_target, args=("all", val), daemon=True).start()

    for idx_p, p in enumerate((20, 50, 80, 100)):
        _make_apple_btn(
            prow, f"{p}%", lambda val=p: preset(val),
            bg=APPLE_ELEV, hover_bg=APPLE_HOVER, press_bg=APPLE_AMBER,
            fg=APPLE_TEXT, font=("Segoe UI Semibold", 8), padx=6, pady=4,
        ).pack(side="left", expand=True, fill="x", padx=(0 if idx_p == 0 else 4, 0))

    # Audio & Media Card
    aud_card = make_card(outer, "DŹWIĘK I MEDIA")
    s_vol, l_vol = add_slider(aud_card, "vol", "Głośność", _state["volume"], APPLE_BLUE, lambda v: set_volume(v))

    medrow = tk.Frame(aud_card, bg=APPLE_CARD)
    medrow.pack(fill="x", padx=12, pady=(2, 10))
    for idx_m, (txt, fn) in enumerate([
        ("⏮", lambda: send_media_key(VK_MEDIA_PREV_TRACK)),
        ("⏯  Play / Pauza", lambda: send_media_key(VK_MEDIA_PLAY_PAUSE)),
        ("⏭", lambda: send_media_key(VK_MEDIA_NEXT_TRACK)),
        ("🔇", lambda: set_mute(not _state["muted"])),
    ]):
        _make_apple_btn(
            medrow, txt, lambda f=fn: threading.Thread(target=f, daemon=True).start(),
            bg=APPLE_ELEV, hover_bg=APPLE_HOVER, press_bg=APPLE_BLUE,
            fg=APPLE_TEXT, font=("Segoe UI Semibold", 9), padx=8, pady=5,
        ).pack(side="left", expand=(idx_m == 1), fill="x", padx=(0 if idx_m == 0 else 4, 0))

    # System Telemetry + Power Footer
    foot = tk.Frame(outer, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
    foot.pack(fill="x", padx=14, pady=(0, 12))
    cpu_var = tk.StringVar(master=root, value=f"CPU {_state['cpu']:.0f}%")
    ram_var = tk.StringVar(master=root, value=f"RAM {_state['ram']:.0f}%")
    gpu_var = tk.StringVar(master=root, value=f"GPU {_state['gpu']:.0f}%")
    mrow = tk.Frame(foot, bg=APPLE_CARD)
    mrow.pack(fill="x", padx=10, pady=(7, 6))
    tk.Label(mrow, textvariable=cpu_var, fg=APPLE_BLUE, bg=APPLE_CARD, font=("Segoe UI Semibold", 8)).pack(side="left", expand=True)
    tk.Label(mrow, textvariable=ram_var, fg=APPLE_CYAN, bg=APPLE_CARD, font=("Segoe UI Semibold", 8)).pack(side="left", expand=True)
    tk.Label(mrow, textvariable=gpu_var, fg=APPLE_GREEN, bg=APPLE_CARD, font=("Segoe UI Semibold", 8)).pack(side="left", expand=True)

    arow = tk.Frame(foot, bg=APPLE_CARD)
    arow.pack(fill="x", padx=10, pady=(0, 3))
    power_hint = tk.StringVar(master=root, value="Najedź na przycisk, aby zobaczyć opis trybu")
    for idx_a, (txt, fn, pcol, desc) in enumerate([
        ("Wygaś", screen_off, APPLE_HOVER, "Wygaś ekrany · PC pracuje i zostaje online w HA"),
        ("Blokuj", lock_screen, APPLE_HOVER, "Blokuj ekran · Win+L (ekran logowania)"),
        ("Uśpij", lambda: suspend_pc(False), APPLE_AMBER, "Uśpij (Modern Standby S0) · szybkie wybudzenie"),
        ("Hibernuj", lambda: suspend_pc(True), APPLE_RED, "Hibernuj (shutdown /h · S4) · ~0 W na noc"),
    ]):
        b = _make_apple_btn(
            arow, txt, lambda f=fn: threading.Thread(target=f, daemon=True).start(),
            bg=APPLE_ELEV, hover_bg=APPLE_HOVER, press_bg=pcol,
            fg=APPLE_TEXT, font=("Segoe UI Semibold", 8), padx=6, pady=5,
        )
        b.pack(side="left", expand=True, fill="x", padx=(0 if idx_a == 0 else 4, 0))
        b.bind("<Enter>", lambda _e, d=desc: power_hint.set(d), add="+")
        b.bind("<Leave>", lambda _e: power_hint.set("Wygaś: online · Uśpij: S0 · Hibernuj: S4 (0 W)"), add="+")
    tk.Label(foot, textvariable=power_hint, fg=APPLE_SUB, bg=APPLE_CARD, font=("Segoe UI", 7)).pack(anchor="center", padx=10, pady=(0, 6))

    def refresh_popup_live():
        if _popup_root is None:
            return
        try:
            cpu_var.set(f"CPU {_state['cpu']:.0f}%")
            ram_var.set(f"RAM {_state['ram']:.0f}%")
            gpu_var.set(f"GPU {_state['gpu']:.0f}%")
            status_var.set("● Home Assistant" if _state["mqtt_connected"] else "● Offline")
            status_lbl.config(fg=APPLE_GREEN if _state["mqtt_connected"] else APPLE_RED)
            _sync_tiles()

            vol, _, _ = get_audio_state()
            now = time.monotonic()
            if vol is not None and (now - last_user_edit["vol"]) > 1.2:
                if s_vol.get() != vol:
                    set_slider_ui(s_vol, l_vol, vol)
            if (now - last_user_edit["all"]) > 1.5:
                if s_all.get() != _state["bri_all"]:
                    set_slider_ui(s_all, l_all, _state["bri_all"])
            if s_ext is not None and (now - last_user_edit["ext"]) > 1.5:
                if s_ext.get() != _state["bri_ext"]:
                    set_slider_ui(s_ext, l_ext, _state["bri_ext"])
            if s_lap is not None and (now - last_user_edit["laptop"]) > 1.5:
                if s_lap.get() != _state["bri_laptop"]:
                    set_slider_ui(s_lap, l_lap, _state["bri_laptop"])

            root.after(600, refresh_popup_live)
        except Exception:
            pass

    root.after(600, refresh_popup_live)

    def on_close():
        global _popup_root
        if _popup_root is not None:
            _popup_root = None
            try:
                root.destroy()
            except Exception:
                pass

    def on_focus_out(_event):
        def _check():
            if _popup_root is not None:
                try:
                    if root.focus_displayof() is None:
                        on_close()
                except Exception:
                    pass
        root.after(120, _check)

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.bind("<Escape>", lambda e: on_close())
    root.bind("<FocusOut>", on_focus_out)
    root.update_idletasks()
    pw = max(356, root.winfo_reqwidth())
    ph = root.winfo_reqheight()
    # Anchor flyout flush above the taskbar right next to the tray icon (SPI_GETWORKAREA)
    wa = wt.RECT()
    if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(wa), 0):
        w_left, w_top, w_right, w_bottom = wa.left, wa.top, wa.right, wa.bottom
    else:
        w_left, w_top = 0, 0
        w_right, w_bottom = root.winfo_screenwidth(), root.winfo_screenheight() - 48
    pt = wt.POINT()
    if _hover_state["x"] > 0 and (time.monotonic() - _hover_state["ts"]) < 5.0:
        cx = _hover_state["x"]
    elif ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        cx = pt.x
    else:
        cx = w_right - pw // 2
    px = max(w_left + 10, min(w_right - pw - 10, cx - pw // 2))
    py = max(w_top + 10, w_bottom - ph - 10)
    root.geometry(f"{pw}x{ph}+{px}+{py}")

    # Smooth, interruptible Apple-style fade-in (100ms)
    def _fade_in(step=1):
        if _popup_root is None:
            return
        try:
            a = min(0.98, step * 0.20)
            root.attributes("-alpha", a)
            if a < 0.98:
                root.after(18, lambda: _fade_in(step + 1))
        except Exception:
            pass

    root.after(10, _fade_in)
    root.after(40, root.focus_force)


def _show_settings_window_on_ui():
    global _settings_root
    if _settings_root is not None:
        try:
            _settings_root.lift()
            _settings_root.focus_force()
            return
        except Exception:
            _settings_root = None

    cfg = load_config()
    cal = get_brightness_calibration(cfg)
    win = tk.Toplevel(_tk_root)
    _settings_root = win
    win.title("WinLink — Ustawienia")
    win.configure(bg=APPLE_BG)
    win.attributes("-topmost", True)
    win.resizable(True, True)

    style = ttk.Style(win)
    style.theme_use("clam")
    style.configure("WL.TNotebook", background=APPLE_BG, borderwidth=0)
    style.configure("WL.TNotebook.Tab", background=APPLE_CARD, foreground=APPLE_SUB, padding=[14, 7], font=("Segoe UI Semibold", 9), borderwidth=0)
    style.map("WL.TNotebook.Tab", background=[("selected", APPLE_ELEV)], foreground=[("selected", APPLE_TEXT)])
    style.configure("WL.TCheckbutton", background=APPLE_BG, foreground=APPLE_TEXT, font=("Segoe UI", 9), indicatorsize=14)
    style.map(
        "WL.TCheckbutton",
        background=[("active", APPLE_BG)],
        foreground=[("active", "#FFFFFF")],
        indicatorcolor=[("selected", APPLE_GREEN), ("!selected", APPLE_ELEV)],
    )
    style.configure("WLSmall.TCheckbutton", background=APPLE_BG, foreground=APPLE_SUB, font=("Segoe UI", 8), indicatorsize=13)
    style.map(
        "WLSmall.TCheckbutton",
        background=[("active", APPLE_BG)],
        foreground=[("active", APPLE_TEXT)],
        indicatorcolor=[("selected", APPLE_GREEN), ("!selected", APPLE_ELEV)],
    )

    tk.Label(win, text="Ustawienia WinLink", fg=APPLE_TEXT, bg=APPLE_BG, font=("Segoe UI Semibold", 13)).pack(anchor="w", padx=16, pady=(12, 4))

    brow = tk.Frame(win, bg=APPLE_BG)
    brow.pack(side="bottom", fill="x", padx=14, pady=(4, 12))
    status_lbl = tk.Label(win, text="", fg=APPLE_RED, bg=APPLE_BG, font=("Segoe UI", 8))
    status_lbl.pack(side="bottom", anchor="w", padx=16)

    nb = ttk.Notebook(win, style="WL.TNotebook")
    nb.pack(fill="both", expand=True, padx=14, pady=(2, 4))

    tab_gen = tk.Frame(nb, bg=APPLE_BG)
    tab_bri = tk.Frame(nb, bg=APPLE_BG)
    nb.add(tab_gen, text="Ogólne i MQTT")
    nb.add(tab_bri, text="Jasność monitorów")

    # ---------------- TAB 1: Ogólne i MQTT (compact 2-col layout) ----------------
    form = tk.Frame(tab_gen, bg=APPLE_BG)
    form.pack(fill="x", padx=10, pady=(8, 2))
    form.columnconfigure(0, weight=3)
    form.columnconfigure(1, weight=2)

    def add_grid_field(row, col, label, value, show=None):
        f = tk.Frame(form, bg=APPLE_BG)
        f.grid(row=row, column=col, sticky="ew", padx=(0 if col == 0 else 8, 0), pady=2)
        tk.Label(f, text=label, fg=APPLE_SUB, bg=APPLE_BG, font=("Segoe UI", 8)).pack(anchor="w")
        var = tk.StringVar(master=win, value=str(value))
        ent = tk.Entry(
            f, textvariable=var, bg=APPLE_CARD, fg=APPLE_TEXT, insertbackground=APPLE_TEXT,
            relief="flat", highlightthickness=1, highlightbackground=APPLE_BORDER, highlightcolor=APPLE_BLUE,
            font=("Segoe UI", 9), show=show or "",
        )
        ent.pack(fill="x", ipady=4, pady=(2, 0))
        return var, ent

    v_host, _ = add_grid_field(0, 0, "Broker MQTT (IP / host)", cfg.get("host", "192.168.1.70"))
    v_port, _ = add_grid_field(0, 1, "Port MQTT", cfg.get("port", 1883))
    v_user, _ = add_grid_field(1, 0, "Użytkownik MQTT", cfg.get("user", ""))
    v_pass, e_pass = add_grid_field(1, 1, "Hasło MQTT", cfg.get("password", ""), show="•")
    v_name, _ = add_grid_field(2, 0, "Nazwa urządzenia w HA", cfg.get("device_name", HOSTNAME))
    v_poll, _ = add_grid_field(2, 1, "Interwał (sekundy)", cfg.get("poll_interval", 4))

    show_pw = tk.BooleanVar(master=win, value=False)
    ttk.Checkbutton(
        tab_gen, text="Pokaż hasło MQTT", variable=show_pw, style="WLSmall.TCheckbutton",
        command=lambda: e_pass.config(show="" if show_pw.get() else "•"),
    ).pack(anchor="w", padx=10, pady=(2, 4))

    v_auto = tk.BooleanVar(master=win, value=get_autostart_enabled())
    ttk.Checkbutton(
        tab_gen, text="Uruchamiaj automatycznie przy starcie Windows", variable=v_auto, style="WL.TCheckbutton",
    ).pack(anchor="w", padx=10, pady=2)

    v_ka = tk.BooleanVar(master=win, value=bool(cfg.get("audio_keepalive", True)))
    ttk.Checkbutton(
        tab_gen, text="Audio Keep-Alive (brak opóźnienia dźwięku po pauzie)", variable=v_ka, style="WL.TCheckbutton",
    ).pack(anchor="w", padx=10, pady=2)

    v_rem = tk.BooleanVar(master=win, value=bool(cfg.get("remote_input", True)))
    ttk.Checkbutton(
        tab_gen, text="Zdalny Touchpad i Klawiatura (serwer WWW :8765)", variable=v_rem, style="WL.TCheckbutton",
    ).pack(anchor="w", padx=10, pady=2)

    v_lhm = tk.BooleanVar(master=win, value=bool(cfg.get("lhm_enabled", True)))
    ttk.Checkbutton(
        tab_gen, text="Odczyt czujników sprzętowych (LibreHardwareMonitor :8085)", variable=v_lhm, style="WL.TCheckbutton",
    ).pack(anchor="w", padx=10, pady=(2, 4))

    tk.Label(tab_gen, text="Wysyłane parametry do Home Assistant:", fg="#b0bac9", bg="#181c24", font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=10, pady=(4, 2))
    pgrid = tk.Frame(tab_gen, bg="#181c24")
    pgrid.pack(fill="x", padx=10, pady=(0, 6))
    v_s_temps = tk.BooleanVar(master=win, value=bool(cfg.get("send_temps", True)))
    v_s_power = tk.BooleanVar(master=win, value=bool(cfg.get("send_power", True)))
    v_s_net = tk.BooleanVar(master=win, value=bool(cfg.get("send_network", True)))
    v_s_disk = tk.BooleanVar(master=win, value=bool(cfg.get("send_disk", True)))
    v_s_win = tk.BooleanVar(master=win, value=bool(cfg.get("send_window", True)))
    for idx_cb, (lbl, var) in enumerate([
        ("Temp. / Wentylator", v_s_temps),
        ("Pobór mocy (W)", v_s_power),
        ("Sieć / Wi-Fi", v_s_net),
        ("Dysk C (%)", v_s_disk),
        ("Aktywne okno", v_s_win),
    ]):
        ttk.Checkbutton(
            pgrid, text=lbl, variable=var, style="WLSmall.TCheckbutton",
        ).grid(row=idx_cb // 2, column=idx_cb % 2, sticky="w", padx=(0, 14), pady=2)

    # ---------------- TAB 2: Jasność monitorów (2-monitor calibration) ----------------
    tk.Label(
        tab_bri,
        text="Dopasowanie jasności 2 ekranów dla wspólnego suwaka (Wszystkie / HA / Auto):\n"
             "Zewnętrzny = clamp(Wejście × Mnożnik + Offset, Min, Max)\n"
             "Laptop = clamp(Wejście, Min, Max)",
        fg="#9fb0c7", bg="#181c24", font=("Segoe UI", 8), justify="left",
    ).pack(anchor="w", padx=10, pady=(8, 6))

    v_ext_off = tk.StringVar(master=win, value=str(cal["ext_offset"]))
    v_ext_mul = tk.StringVar(master=win, value=f"{cal['ext_multiplier']:.2f}")
    v_ext_min = tk.StringVar(master=win, value=str(cal["ext_min"]))
    v_ext_max = tk.StringVar(master=win, value=str(cal["ext_max"]))
    v_lap_min = tk.StringVar(master=win, value=str(cal["laptop_min"]))
    v_lap_max = tk.StringVar(master=win, value=str(cal["laptop_max"]))
    v_sys_min = tk.StringVar(master=win, value=str(cal["sys_min"]))
    v_sys_max = tk.StringVar(master=win, value=str(cal["sys_max"]))

    def make_spin(parent, var, from_, to_, inc=1, fmt=None, width=8):
        kw = dict(
            from_=from_, to=to_, increment=inc, textvariable=var, width=width,
            bg="#232a36", fg="#ffffff", buttonbackground="#2f3b52",
            insertbackground="#ffffff", relief="flat", font=("Segoe UI", 10),
        )
        if fmt:
            kw["format"] = fmt
        return tk.Spinbox(parent, **kw)

    # System / Auto brightness limits box
    sys_box = tk.Frame(tab_bri, bg=APPLE_CARD, highlightthickness=1, highlightbackground=APPLE_BORDER)
    sys_box.pack(fill="x", padx=10, pady=(2, 6))
    tk.Label(sys_box, text="Limity sterowania przez system / HA (Auto)", fg=APPLE_GREEN, bg=APPLE_CARD, font=("Segoe UI Semibold", 9)).grid(
        row=0, column=0, columnspan=4, sticky="w", padx=10, pady=(6, 4)
    )
    tk.Label(sys_box, text="Min Auto (%):", fg=APPLE_TEXT, bg=APPLE_CARD, font=("Segoe UI", 9)).grid(row=1, column=0, sticky="w", padx=(10, 4), pady=(2, 8))
    make_spin(sys_box, v_sys_min, 0, 100, 1).grid(row=1, column=1, sticky="w", padx=(0, 12), pady=(2, 8))
    tk.Label(sys_box, text="Max Auto (%):", fg=APPLE_TEXT, bg=APPLE_CARD, font=("Segoe UI", 9)).grid(row=1, column=2, sticky="w", padx=(4, 4), pady=(2, 8))
    make_spin(sys_box, v_sys_max, 0, 100, 1).grid(row=1, column=3, sticky="w", padx=(0, 10), pady=(2, 8))

    v_fn_sync = tk.BooleanVar(master=win, value=bool(cfg.get("sync_laptop_keys", True)))
    ttk.Checkbutton(
        tab_bri, text="Synchronizuj 2. ekran z przyciskami jasności laptopa (Fn)",
        variable=v_fn_sync, style="WL.TCheckbutton",
    ).pack(anchor="w", padx=10, pady=(0, 4))

    # External monitor box
    ext_box = tk.Frame(tab_bri, bg="#212733", highlightthickness=1, highlightbackground="#2f3848")
    ext_box.pack(fill="x", padx=10, pady=(2, 6))
    ext_title = f"Monitor zewnętrzny ({_state['ext_name']})"
    tk.Label(ext_box, text=ext_title, fg="#ffb74d", bg="#212733", font=("Segoe UI", 9, "bold")).grid(
        row=0, column=0, columnspan=4, sticky="w", padx=10, pady=(6, 4)
    )
    tk.Label(ext_box, text="Offset (%):", fg="#d0d7e2", bg="#212733", font=("Segoe UI", 9)).grid(row=1, column=0, sticky="w", padx=(10, 4), pady=4)
    make_spin(ext_box, v_ext_off, -100, 100, 1).grid(row=1, column=1, sticky="w", padx=(0, 12), pady=4)
    tk.Label(ext_box, text="Mnożnik:", fg="#d0d7e2", bg="#212733", font=("Segoe UI", 9)).grid(row=1, column=2, sticky="w", padx=(4, 4), pady=4)
    make_spin(ext_box, v_ext_mul, 0.1, 3.0, 0.05, fmt="%.2f").grid(row=1, column=3, sticky="w", padx=(0, 10), pady=4)

    tk.Label(ext_box, text="Min (%):", fg="#d0d7e2", bg="#212733", font=("Segoe UI", 9)).grid(row=2, column=0, sticky="w", padx=(10, 4), pady=(2, 8))
    make_spin(ext_box, v_ext_min, 0, 100, 1).grid(row=2, column=1, sticky="w", padx=(0, 12), pady=(2, 8))
    tk.Label(ext_box, text="Max (%):", fg="#d0d7e2", bg="#212733", font=("Segoe UI", 9)).grid(row=2, column=2, sticky="w", padx=(4, 4), pady=(2, 8))
    make_spin(ext_box, v_ext_max, 0, 100, 1).grid(row=2, column=3, sticky="w", padx=(0, 10), pady=(2, 8))

    # Laptop screen box
    lap_box = tk.Frame(tab_bri, bg="#212733", highlightthickness=1, highlightbackground="#2f3848")
    lap_box.pack(fill="x", padx=10, pady=(0, 6))
    tk.Label(lap_box, text="Ekran Laptopa (WMI)", fg="#ffd54f", bg="#212733", font=("Segoe UI", 9, "bold")).grid(
        row=0, column=0, columnspan=4, sticky="w", padx=10, pady=(6, 4)
    )
    tk.Label(lap_box, text="Min (%):", fg="#d0d7e2", bg="#212733", font=("Segoe UI", 9)).grid(row=1, column=0, sticky="w", padx=(10, 4), pady=(2, 8))
    make_spin(lap_box, v_lap_min, 0, 100, 1).grid(row=1, column=1, sticky="w", padx=(0, 12), pady=(2, 8))
    tk.Label(lap_box, text="Max (%):", fg="#d0d7e2", bg="#212733", font=("Segoe UI", 9)).grid(row=1, column=2, sticky="w", padx=(4, 4), pady=(2, 8))
    make_spin(lap_box, v_lap_max, 0, 100, 1).grid(row=1, column=3, sticky="w", padx=(0, 10), pady=(2, 8))

    # Live preview table
    prev_box = tk.Frame(tab_bri, bg="#1d232e", highlightthickness=1, highlightbackground="#2c3647")
    prev_box.pack(fill="x", padx=10, pady=(0, 6))
    tk.Label(prev_box, text="Podgląd przeliczenia (Wejście → Laptop / Zewnętrzny):", fg="#90caf9", bg="#1d232e", font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=8, pady=(5, 2))
    prev_var = tk.StringVar(master=win, value="")
    tk.Label(prev_box, textvariable=prev_var, fg="#e6edf3", bg="#1d232e", font=("Consolas", 9), justify="left").pack(anchor="w", padx=8, pady=(0, 6))

    # Live test slider (Apple Pill Slider)
    test_frame = tk.Frame(tab_bri, bg=APPLE_BG)
    test_frame.pack(fill="x", padx=10, pady=(2, 6))
    test_hdr = tk.Frame(test_frame, bg=APPLE_BG)
    test_hdr.pack(fill="x", pady=(0, 3))
    tk.Label(test_hdr, text="Test na żywo (Wszystkie):", fg=APPLE_TEXT, bg=APPLE_BG, font=("Segoe UI", 9)).pack(side="left")
    test_lbl = tk.StringVar(master=win, value=f"{_state['bri_all']}%")
    tk.Label(test_hdr, textvariable=test_lbl, fg=APPLE_AMBER, bg=APPLE_BG, font=("Segoe UI Semibold", 9)).pack(side="right")
    test_val_box = {"v": int(_state["bri_all"])}
    test_timer = {"id": None}

    def parse_cal_fields():
        ext_off = int(round(float(v_ext_off.get().strip().replace(",", ".") or "0")))
        ext_mul = float(v_ext_mul.get().strip().replace(",", ".") or "1.0")
        ext_min = int(round(float(v_ext_min.get().strip().replace(",", ".") or "0")))
        ext_max = int(round(float(v_ext_max.get().strip().replace(",", ".") or "100")))
        lap_min = int(round(float(v_lap_min.get().strip().replace(",", ".") or "0")))
        lap_max = int(round(float(v_lap_max.get().strip().replace(",", ".") or "100")))
        sys_min = int(round(float(v_sys_min.get().strip().replace(",", ".") or "0")))
        sys_max = int(round(float(v_sys_max.get().strip().replace(",", ".") or "100")))
        if not (-100 <= ext_off <= 100):
            raise ValueError("Offset musi być w zakresie -100..100")
        if not (0.1 <= ext_mul <= 3.0):
            raise ValueError("Mnożnik musi być w zakresie 0.10..3.00")
        if not (0 <= ext_min <= 100 and 0 <= ext_max <= 100 and ext_min <= ext_max):
            raise ValueError("Min/Max zewnętrznego: 0..100 (Min ≤ Max)")
        if not (0 <= lap_min <= 100 and 0 <= lap_max <= 100 and lap_min <= lap_max):
            raise ValueError("Min/Max laptopa: 0..100 (Min ≤ Max)")
        if not (0 <= sys_min <= 100 and 0 <= sys_max <= 100 and sys_min <= sys_max):
            raise ValueError("Min/Max Auto: 0..100 (Min ≤ Max)")
        return {
            "ext_offset": ext_off,
            "ext_multiplier": round(ext_mul, 3),
            "ext_min": ext_min,
            "ext_max": ext_max,
            "laptop_min": lap_min,
            "laptop_max": lap_max,
            "sys_min": sys_min,
            "sys_max": sys_max,
        }

    def update_preview(*_args):
        try:
            c = parse_cal_fields()
            lines = []
            for sample in (0, 25, 50, 75, 100):
                clamped = max(c["sys_min"], min(c["sys_max"], sample))
                lv, ev = map_brightness(clamped, c)
                lines.append(f"  {sample:3d}%  →  Laptop: {lv:3d}%   |   Zew.: {ev:3d}%")
            prev_var.set("\n".join(lines))
            cur_m = int(round(test_val_box["v"]))
            lv, ev = map_brightness(max(c["sys_min"], min(c["sys_max"], cur_m)), c)
            test_lbl.set(f"{cur_m}%  (L:{lv}% / Z:{ev}%)")
        except Exception:
            prev_var.set("  Wpisz poprawne wartości liczbowe...")

    for sv in (v_ext_off, v_ext_mul, v_ext_min, v_ext_max, v_lap_min, v_lap_max, v_sys_min, v_sys_max):
        sv.trace_add("write", update_preview)
    update_preview()

    def apply_brightness_now(master_val=None):
        try:
            parsed = parse_cal_fields()
        except ValueError as ex:
            status_lbl.config(text=str(ex), fg="#ef5350")
            return
        clean = save_brightness_calibration(parsed)
        set_sync_laptop_keys(bool(v_fn_sync.get()))
        v_ext_off.set(str(clean["ext_offset"]))
        v_ext_mul.set(f"{clean['ext_multiplier']:.2f}")
        v_ext_min.set(str(clean["ext_min"]))
        v_ext_max.set(str(clean["ext_max"]))
        v_lap_min.set(str(clean["laptop_min"]))
        v_lap_max.set(str(clean["laptop_max"]))
        v_sys_min.set(str(clean["sys_min"]))
        v_sys_max.set(str(clean["sys_max"]))
        tgt = _state["bri_all"] if master_val is None else int(round(master_val))
        clamped = max(clean["sys_min"], min(clean["sys_max"], tgt))
        lv, ev = map_brightness(clamped, clean)
        status_lbl.config(text=f"Zastosowano (Auto {tgt}%→{clamped}% | Laptop {lv}%, Zew. {ev}%)", fg="#66bb6a")
        threading.Thread(target=set_brightness_target, args=("all", tgt, True), daemon=True).start()

    def on_test_slide(v):
        iv = int(round(float(v)))
        test_val_box["v"] = iv
        try:
            c = parse_cal_fields()
            clamped = max(c["sys_min"], min(c["sys_max"], iv))
            lv, ev = map_brightness(clamped, c)
            test_lbl.set(f"{iv}%  (L:{lv}% / Z:{ev}%)")
        except Exception:
            test_lbl.set(f"{iv}%")
        if test_timer["id"] is not None:
            win.after_cancel(test_timer["id"])
        test_timer["id"] = win.after(100, lambda val=iv: apply_brightness_now(val))

    ApplePillSlider(test_frame, value=_state["bri_all"], accent=APPLE_AMBER, bg=APPLE_BG, height=24, on_change=on_test_slide).pack(fill="x")

    def reset_calibration():
        v_ext_off.set("0")
        v_ext_mul.set("1.00")
        v_ext_min.set("0")
        v_ext_max.set("100")
        v_lap_min.set("0")
        v_lap_max.set("100")
        v_sys_min.set("0")
        v_sys_max.set("100")
        apply_brightness_now()

    bri_btns = tk.Frame(tab_bri, bg="#181c24")
    bri_btns.pack(fill="x", padx=10, pady=(2, 8))
    tk.Button(
        bri_btns, text="Zapisz i zastosuj (bez restartu)", bg="#1565c0", fg="#ffffff",
        activebackground="#1976d2", activeforeground="#ffffff", relief="flat",
        font=("Segoe UI", 9, "bold"), command=apply_brightness_now,
    ).pack(side="left", expand=True, fill="x", padx=(0, 4), ipady=4)
    tk.Button(
        bri_btns, text="Resetuj (1:1)", bg="#374151", fg="#ffffff",
        activebackground="#4b5563", activeforeground="#ffffff", relief="flat",
        font=("Segoe UI", 9, "bold"), command=reset_calibration,
    ).pack(side="right", padx=(4, 0), ipadx=10, ipady=4)

    def on_close():
        global _settings_root
        if _settings_root is not None:
            _settings_root = None
            try:
                win.destroy()
            except Exception:
                pass

    def on_save():
        try:
            port = int(v_port.get().strip() or "1883")
            poll = max(1, min(60, int(v_poll.get().strip() or "4")))
        except ValueError:
            status_lbl.config(text="Port i interwał muszą być liczbami!", fg="#ef5350")
            return
        try:
            parsed_cal = parse_cal_fields()
        except ValueError as ex:
            status_lbl.config(text=str(ex), fg="#ef5350")
            nb.select(tab_bri)
            return
        host = v_host.get().strip()
        if not host:
            status_lbl.config(text="Podaj adres brokera MQTT!", fg="#ef5350")
            nb.select(tab_gen)
            return
        new_cfg = {
            "host": host,
            "port": port,
            "user": v_user.get().strip(),
            "password": v_pass.get(),
            "device_name": v_name.get().strip() or socket.gethostname(),
            "poll_interval": poll,
            "audio_keepalive": bool(v_ka.get()),
            "auto_brightness": bool(cfg.get("auto_brightness", False)),
            "remote_input": bool(v_rem.get()),
            "remote_port": int(cfg.get("remote_port", 8765)),
            "lhm_enabled": bool(v_lhm.get()),
            "send_temps": bool(v_s_temps.get()),
            "send_power": bool(v_s_power.get()),
            "send_network": bool(v_s_net.get()),
            "send_disk": bool(v_s_disk.get()),
            "send_window": bool(v_s_win.get()),
            "bri_ext_offset": parsed_cal["ext_offset"],
            "bri_ext_multiplier": parsed_cal["ext_multiplier"],
            "bri_ext_min": parsed_cal["ext_min"],
            "bri_ext_max": parsed_cal["ext_max"],
            "bri_laptop_min": parsed_cal["laptop_min"],
            "bri_laptop_max": parsed_cal["laptop_max"],
            "bri_sys_min": parsed_cal["sys_min"],
            "bri_sys_max": parsed_cal["sys_max"],
            "sync_laptop_keys": bool(v_fn_sync.get()),
        }
        CONFIG_PATH.write_text(json.dumps(new_cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        set_autostart_enabled(v_auto.get())
        on_close()
        threading.Thread(target=restart_self, daemon=True).start()

    tk.Button(
        brow, text="Zapisz i uruchom ponownie", bg="#2e7d32", fg="#ffffff",
        activebackground="#388e3c", activeforeground="#ffffff", relief="flat",
        font=("Segoe UI", 9, "bold"), command=on_save,
    ).pack(side="left", expand=True, fill="x", padx=(0, 4), ipady=4)
    tk.Button(
        brow, text="Anuluj", bg="#2d3548", fg="#ffffff",
        activebackground="#414d69", activeforeground="#ffffff", relief="flat",
        font=("Segoe UI", 9, "bold"), command=on_close,
    ).pack(side="right", padx=(4, 0), ipadx=12, ipady=4)

    win.protocol("WM_DELETE_WINDOW", on_close)
    win.bind("<Escape>", lambda e: on_close())
    win.update_idletasks()
    sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
    w = max(440, min(win.winfo_reqwidth() + 20, sw - 40))
    h = min(win.winfo_reqheight() + 14, sh - 80)
    win.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")
    win.minsize(420, min(h, 460))
    win.after(50, win.focus_force)


# ---------------------------------------------------------------------------
# MQTT Discovery & Telemetry Loop
# ---------------------------------------------------------------------------
def publish_discovery(client: mqtt.Client) -> None:
    def disc(comp: str, obj_id: str, payload: dict) -> None:
        base = {
            "unique_id": f"{DEV_ID}_{obj_id}",
            "default_entity_id": f"{comp}.{SLUG}_winlink_{obj_id}",
            "device": DEVICE_INFO,
            "availability": [{"topic": AVAIL_TOPIC, "payload_available": "online", "payload_not_available": "offline"}],
        }
        base.update(payload)
        client.publish(f"{DISC_PREFIX}/{comp}/{DEV_ID}/{obj_id}/config", json.dumps(base), retain=True)

    disc("number", "volume", {
        "name": "Głośność", "icon": "mdi:volume-high",
        "state_topic": f"{PREFIX}/volume", "command_topic": f"{PREFIX}/cmd/volume",
        "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
    })
    disc("number", "brightness", {
        "name": "Jasność (Wszystkie)", "icon": "mdi:brightness-6",
        "state_topic": f"{PREFIX}/brightness", "command_topic": f"{PREFIX}/cmd/brightness",
        "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
    })
    if _state["has_laptop"]:
        disc("number", "brightness_laptop", {
            "name": "Jasność Laptop", "icon": "mdi:laptop",
            "state_topic": f"{PREFIX}/brightness_laptop", "command_topic": f"{PREFIX}/cmd/brightness_laptop",
            "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
        })
    if _state["has_ext"]:
        disc("number", "brightness_lg", {
            "name": f"Jasność {_state['ext_name']}", "icon": "mdi:monitor",
            "state_topic": f"{PREFIX}/brightness_lg", "command_topic": f"{PREFIX}/cmd/brightness_lg",
            "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
        })
    disc("switch", "mute", {
        "name": "Wyciszenie", "icon": "mdi:volume-mute",
        "state_topic": f"{PREFIX}/mute", "command_topic": f"{PREFIX}/cmd/mute",
        "payload_on": "ON", "payload_off": "OFF",
    })
    disc("switch", "auto_brightness", {
        "name": "Auto jasność", "icon": "mdi:brightness-auto",
        "state_topic": f"{PREFIX}/auto_brightness", "command_topic": f"{PREFIX}/cmd/auto_brightness",
        "payload_on": "ON", "payload_off": "OFF",
    })
    disc("switch", "lg32_sync", {
        "name": "Synchro Ambient", "icon": "mdi:television-ambient-light",
        "state_topic": f"{PREFIX}/lg32_sync", "command_topic": f"{PREFIX}/cmd/lg32_sync",
        "payload_on": "ON", "payload_off": "OFF",
    })
    disc("number", "bri_sys_min", {
        "name": "Auto: Min jasność", "icon": "mdi:brightness-4",
        "entity_category": "config",
        "state_topic": f"{PREFIX}/bri_sys_min", "command_topic": f"{PREFIX}/cmd/bri_sys_min",
        "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "box",
    })
    disc("number", "bri_sys_max", {
        "name": "Auto: Max jasność", "icon": "mdi:brightness-7",
        "entity_category": "config",
        "state_topic": f"{PREFIX}/bri_sys_max", "command_topic": f"{PREFIX}/cmd/bri_sys_max",
        "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "box",
    })

    for bid, bname, bicon in [
        ("play_pause", "Play / Pause", "mdi:play-pause"),
        ("next", "Następny utwór", "mdi:skip-next"),
        ("prev", "Poprzedni utwór", "mdi:skip-previous"),
        ("screen_off", "Wygaś ekrany", "mdi:monitor-off"),
        ("lock", "Zablokuj ekran", "mdi:lock"),
        ("sleep", "Uśpij", "mdi:power-sleep"),
        ("hibernate", "Hibernuj", "mdi:snowflake"),
        ("restart", "Restart", "mdi:restart"),
        ("shutdown", "Wyłącz", "mdi:power"),
    ]:
        disc("button", bid, {"name": bname, "icon": bicon, "command_topic": f"{PREFIX}/cmd/{bid}", "payload_press": "PRESS"})

    disc("binary_sensor", "status", {"name": "Online", "device_class": "connectivity", "state_topic": AVAIL_TOPIC, "payload_on": "online", "payload_off": "offline"})
    disc("binary_sensor", "display_on", {"name": "Ekran włączony", "icon": "mdi:monitor", "state_topic": f"{PREFIX}/display_on", "payload_on": "ON", "payload_off": "OFF"})
    disc("binary_sensor", "audio_playing", {"name": "Odtwarza dźwięk", "icon": "mdi:music-note", "state_topic": f"{PREFIX}/audio_playing", "payload_on": "ON", "payload_off": "OFF"})
    if psutil.sensors_battery() is not None:
        disc("binary_sensor", "charging", {"name": "Ładowanie", "device_class": "battery_charging", "state_topic": f"{PREFIX}/charging", "payload_on": "ON", "payload_off": "OFF"})

    cfg_now = load_config()
    sensors = [
        ("active_window", "Aktywne okno", "mdi:application", None, None, bool(cfg_now.get("send_window", True))),
        ("cpu", "CPU", "mdi:cpu-64-bit", "%", None, True),
        ("cpu_freq", "Taktowanie CPU", "mdi:speedometer", "MHz", "frequency", True),
        ("ram", "RAM", "mdi:memory", "%", None, True),
        ("gpu", "GPU", "mdi:expansion-card", "%", None, True),
        ("disk_c", "Dysk C", "mdi:harddisk", "%", None, bool(cfg_now.get("send_disk", True))),
        ("net_down", "Pobieranie", "mdi:download-network", "KB/s", None, bool(cfg_now.get("send_network", True))),
        ("net_up", "Wysyłanie", "mdi:upload-network", "KB/s", None, bool(cfg_now.get("send_network", True))),
        ("wifi_speed", "Prędkość łącza", "mdi:wifi-arrow-up-down", "Mbps", None, bool(cfg_now.get("send_network", True))),
        ("power_w", "Moc (bateria)", "mdi:battery-charging", "W", "power", bool(cfg_now.get("send_power", True))),
        ("cpu_power", "Moc CPU", "mdi:lightning-bolt", "W", "power", bool(cfg_now.get("lhm_enabled", True)) and bool(cfg_now.get("send_power", True))),
        ("cpu_temp", "Temp. CPU", "mdi:thermometer", "°C", "temperature", bool(cfg_now.get("lhm_enabled", True)) and bool(cfg_now.get("send_temps", True))),
        ("gpu_temp", "Temp. GPU", "mdi:thermometer", "°C", "temperature", bool(cfg_now.get("lhm_enabled", True)) and bool(cfg_now.get("send_temps", True))),
        ("disk_temp", "Temp. Dysku", "mdi:harddisk", "°C", "temperature", bool(cfg_now.get("lhm_enabled", True)) and bool(cfg_now.get("send_temps", True))),
        ("fan_rpm", "Wentylator", "mdi:fan", "RPM", None, bool(cfg_now.get("lhm_enabled", True)) and bool(cfg_now.get("send_temps", True))),
        ("uptime", "Czas pracy", "mdi:clock-outline", "h", None, True),
        ("monitors", "Liczba ekranów", "mdi:monitor-multiple", None, None, True),
    ]
    if psutil.sensors_battery() is not None:
        sensors.append(("battery", "Bateria", "mdi:battery", "%", "battery", True))

    for sid, sname, sicon, unit, dclass, enabled in sensors:
        if not enabled:
            # Publish empty retained discovery payload so Home Assistant removes disabled sensors cleanly!
            client.publish(f"{DISC_PREFIX}/sensor/{DEV_ID}/{sid}/config", "", retain=True)
            continue
        p = {"name": sname, "icon": sicon, "state_topic": f"{PREFIX}/{sid}"}
        if unit:
            p["unit_of_measurement"] = unit
            p["state_class"] = "measurement"
        if dclass:
            p["device_class"] = dclass
        disc("sensor", sid, p)

    log.info("Published MQTT discovery configs for %s", DEV_NAME)


def mqtt_worker(cfg: dict):
    global _mqtt_client
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"{DEV_ID}_{os.getpid()}")
    _mqtt_client = client
    client.username_pw_set(cfg["user"], cfg["password"])
    client.will_set(AVAIL_TOPIC, "offline", qos=1, retain=True)

    def on_connect(c, userdata, flags, reason_code, properties):
        if reason_code == 0:
            _state["mqtt_connected"] = True
            log.info("Connected to MQTT broker %s:%s", cfg["host"], cfg["port"])
            c.publish(AVAIL_TOPIC, "online", qos=1, retain=True)
            c.subscribe(f"{PREFIX}/cmd/#")
            publish_discovery(c)
            c.publish(f"{PREFIX}/auto_brightness", "ON" if _state["auto_brightness"] else "OFF", retain=True)
            c.publish(f"{PREFIX}/lg32_sync", "ON" if _state["lg32_sync"] else "OFF", retain=True)
            c.publish(f"{PREFIX}/display_on", "ON" if _state["display_on"] else "OFF", qos=1, retain=True)
            cal_init = get_brightness_calibration()
            c.publish(f"{PREFIX}/bri_sys_min", str(cal_init["sys_min"]), retain=True)
            c.publish(f"{PREFIX}/bri_sys_max", str(cal_init["sys_max"]), retain=True)
            update_tray_icon()
        else:
            log.error("MQTT connect failed: %s", reason_code)

    def on_disconnect(c, userdata, flags, reason_code, properties):
        _state["mqtt_connected"] = False
        update_tray_icon()

    def on_message(c, userdata, msg):
        cmd = msg.topic.split("/")[-1]
        payload = msg.payload.decode("utf-8", errors="ignore").strip()
        log.info("Command %s = %s", cmd, payload)

        def run_cmd():
            if cmd == "volume":
                set_volume(payload)
            elif cmd == "mute":
                set_mute(payload.upper() == "ON")
            elif cmd == "auto_brightness":
                set_auto_brightness(payload.upper() == "ON")
            elif cmd == "lg32_sync":
                set_lg32_sync(payload.upper() == "ON")
            elif cmd == "bri_sys_min":
                try:
                    save_brightness_calibration({"sys_min": int(round(float(payload)))})
                    if _state["auto_brightness"]:
                        set_brightness_target("all", _state["bri_all"], from_auto=True)
                except Exception:
                    pass
            elif cmd == "bri_sys_max":
                try:
                    save_brightness_calibration({"sys_max": int(round(float(payload)))})
                    if _state["auto_brightness"]:
                        set_brightness_target("all", _state["bri_all"], from_auto=True)
                except Exception:
                    pass
            elif cmd == "brightness":
                set_brightness_target("all", payload, from_auto=True)
            elif cmd == "brightness_laptop":
                set_brightness_target("laptop", payload, from_auto=True)
            elif cmd in ("brightness_lg", "brightness_ext"):
                set_brightness_target("ext", payload, from_auto=True)
            elif cmd == "play_pause":
                send_media_key(VK_MEDIA_PLAY_PAUSE)
            elif cmd == "next":
                send_media_key(VK_MEDIA_NEXT_TRACK)
            elif cmd == "prev":
                send_media_key(VK_MEDIA_PREV_TRACK)
            elif cmd == "screen_off":
                screen_off()
            elif cmd == "lock":
                lock_screen()
            elif cmd == "sleep":
                suspend_pc(hibernate=False)
            elif cmd == "hibernate":
                suspend_pc(hibernate=True)
            elif cmd == "restart":
                c.publish(AVAIL_TOPIC, "offline", qos=1, retain=True)
                subprocess.Popen(["shutdown", "/r", "/t", "2"])
            elif cmd == "shutdown":
                c.publish(AVAIL_TOPIC, "offline", qos=1, retain=True)
                subprocess.Popen(["shutdown", "/s", "/t", "2"])

        threading.Thread(target=run_cmd, daemon=True).start()

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.reconnect_delay_set(min_delay=2, max_delay=30)
    client.connect_async(cfg["host"], int(cfg.get("port", 1883)), keepalive=30)
    client.loop_start()

    prev_net = psutil.net_io_counters()
    prev_ts = time.monotonic()
    loop_count = 0

    while not _stop_event.is_set():
        try:
            now = time.monotonic()
            dt = max(0.5, now - prev_ts)
            # Hold ES_SYSTEM_REQUIRED on this persistent thread while screen_off is active
            # so Windows 11 Modern Standby does not freeze WinLink / drop MQTT
            want_awake = bool(_state.get("keep_awake_screen_off"))
            if want_awake != getattr(mqtt_worker, "_awake_held", False):
                ctypes.windll.kernel32.SetThreadExecutionState(
                    (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if want_awake else ES_CONTINUOUS
                )
                mqtt_worker._awake_held = want_awake

            if dt > 30:
                log.info("System resume from sleep detected (dt=%.0fs) — refreshing sensors & MQTT", dt)
                try:
                    globals()["_gpu_mon"] = GpuMonitor()
                except Exception:
                    pass
                if cfg.get("audio_keepalive", True):
                    stop_audio_keepalive()
                    start_audio_keepalive()
                # On every resume from sleep, enable Auto-brightness & LG32 sync by default
                set_auto_brightness(True)
                set_lg32_sync(True)
                client.publish(AVAIL_TOPIC, "online", qos=1, retain=True)
            net = psutil.net_io_counters()
            down_kbs = round((net.bytes_recv - prev_net.bytes_recv) / 1024.0 / dt, 1)
            up_kbs = round((net.bytes_sent - prev_net.bytes_sent) / 1024.0 / dt, 1)
            prev_net, prev_ts = net, now

            if not hasattr(mqtt_worker, "_pub_cache"):
                mqtt_worker._pub_cache = {}
            def pub_smart(key, val, delta=None, active_min=None, max_age=30.0):
                prev = mqtt_worker._pub_cache.get(key)
                send = False
                if prev is None:
                    send = True
                else:
                    pv, pt = prev
                    if (now - pt) >= max_age:
                        send = True
                    elif active_min is not None and isinstance(val, (int, float)) and val >= active_min:
                        send = True
                    elif delta is None:
                        if val != pv:
                            send = True
                    elif isinstance(val, (int, float)) and isinstance(pv, (int, float)):
                        if abs(val - pv) >= delta and val != pv:
                            send = True
                    elif val != pv:
                        send = True
                if send:
                    client.publish(f"{PREFIX}/{key}", str(val), retain=True)
                    mqtt_worker._pub_cache[key] = (val, now)

            vol, muted, playing = get_audio_state()
            if vol is not None:
                pub_smart("volume", vol, delta=1, max_age=60.0)
            if muted is not None:
                pub_smart("mute", "ON" if muted else "OFF", max_age=60.0)
            pub_smart("audio_playing", "ON" if playing else "OFF", max_age=60.0)

            cpu = round(psutil.cpu_percent(interval=None), 1)
            ram = round(psutil.virtual_memory().percent, 1)
            gpu = _gpu_mon.read()
            _state["cpu"] = cpu
            _state["ram"] = ram
            _state["gpu"] = gpu

            global _last_bri_poll_ts
            if (now - _last_bri_poll_ts) >= 15.0:
                _last_bri_poll_ts = now
                a, l, e, mcnt = read_brightness()
                if a is not None: pub_smart("brightness", a, delta=1, max_age=60.0)
                if l is not None: pub_smart("brightness_laptop", l, delta=1, max_age=60.0)
                if e is not None: pub_smart("brightness_lg", e, delta=1, max_age=60.0)
                pub_smart("monitors", mcnt, delta=1, max_age=60.0)
            elif loop_count % 4 == 0:
                update_tray_icon()

            if cfg.get("send_window", True):
                pub_smart("active_window", get_active_window(), max_age=60.0)
            pub_smart("cpu", cpu, delta=4.0, max_age=30.0)
            pub_smart("ram", ram, delta=1.0, max_age=60.0)
            pub_smart("gpu", gpu, delta=4.0, max_age=30.0)
            if cfg.get("send_disk", True) and loop_count % 15 == 0:
                pub_smart("disk_c", round(psutil.disk_usage("C:\\").percent, 1), delta=0.2, max_age=120.0)
            if cfg.get("send_network", True):
                pub_smart("net_down", down_kbs, delta=150.0, active_min=250.0, max_age=15.0)
                pub_smart("net_up", up_kbs, delta=150.0, active_min=250.0, max_age=15.0)
                if loop_count % 5 == 0:
                    try:
                        stats = psutil.net_if_stats()
                        spd = max((s.speed for n, s in stats.items() if s.isup and s.speed > 0 and "loopback" not in n.lower()), default=0)
                        pub_smart("wifi_speed", spd, delta=20, max_age=60.0)
                    except Exception:
                        pass
            if loop_count % 12 == 0:
                if cfg.get("send_power", True):
                    try:
                        import win32com.client
                        CoInitialize()
                        wmi_obj = win32com.client.GetObject(r"winmgmts:\\.\root\wmi")
                        for b in wmi_obj.ExecQuery("SELECT ChargeRate, DischargeRate FROM BatteryStatus"):
                            mw = max(int(b.ChargeRate or 0), int(b.DischargeRate or 0))
                            pub_smart("power_w", round(mw / 1000.0, 1), delta=1.5, max_age=60.0)
                            break
                    except Exception:
                        pass
                lhm_freq = None
                if cfg.get("lhm_enabled", True) and (cfg.get("send_temps", True) or cfg.get("send_power", True)):
                    lhm = read_lhm_sensors()
                    lhm_freq = lhm.get("cpu_freq")
                    for k, v in lhm.items():
                        if v is not None:
                            if k == "cpu_power" and not cfg.get("send_power", True):
                                continue
                            if k not in ("cpu_power", "cpu_freq") and not cfg.get("send_temps", True):
                                continue
                            dlt = 200 if k == "cpu_freq" else (1.5 if k == "cpu_power" else 2.0)
                            pub_smart(k, v, delta=dlt, max_age=60.0)
                if lhm_freq is None:
                    try:
                        f = psutil.cpu_freq()
                        if f and f.current:
                            pub_smart("cpu_freq", round(f.current), delta=200, max_age=60.0)
                    except Exception:
                        pass
            if loop_count % 15 == 0:
                pub_smart("uptime", round((time.time() - psutil.boot_time()) / 3600.0, 1), delta=0.1, max_age=120.0)

            if loop_count % 5 == 0:
                bat = psutil.sensors_battery()
                if bat is not None:
                    pub_smart("battery", round(bat.percent), delta=1, max_age=120.0)
                    pub_smart("charging", "ON" if bat.power_plugged else "OFF", max_age=120.0)

            if loop_count % 45 == 0:
                # Built-in circadian fallback ONLY when disconnected from Home Assistant!
                if _state["auto_brightness"] and not _state["mqtt_connected"]:
                    tgt = compute_circadian_brightness()
                    if abs(_state["bri_all"] - tgt) >= 2:
                        set_brightness_target("all", tgt, from_auto=True)
                if _state["mqtt_connected"]:
                    client.publish(AVAIL_TOPIC, "online", qos=1, retain=True)
                    client.publish(f"{PREFIX}/auto_brightness", "ON" if _state["auto_brightness"] else "OFF", retain=True)
                    client.publish(f"{PREFIX}/lg32_sync", "ON" if _state["lg32_sync"] else "OFF", retain=True)

            loop_count += 1
        except Exception as ex:
            log.error("Telemetry loop error: %s", ex)
        _stop_event.wait(1)

    client.publish(AVAIL_TOPIC, "offline", qos=1, retain=True)
    client.loop_stop()
    client.disconnect()


def main():
    global _tray_icon
    if not _ensure_single_instance():
        log.info("WinLink is already running — signaling existing instance to open popup")
        try:
            TRIGGER_PATH.write_text("open", encoding="utf-8")
        except Exception:
            pass
        return
    cfg = load_config()
    _state["auto_brightness"] = True
    _state["lg32_sync"] = True
    read_brightness()
    get_audio_state()
    _state["cpu"] = round(psutil.cpu_percent(interval=None), 1)
    _state["ram"] = round(psutil.virtual_memory().percent, 1)
    _state["gpu"] = _gpu_mon.read()

    if cfg.get("audio_keepalive", True):
        start_audio_keepalive()
    if cfg.get("remote_input", True):
        start_remote_input_server(int(cfg.get("remote_port", 8765)))
    if _state["auto_brightness"]:
        threading.Thread(target=set_brightness_target, args=("all", compute_circadian_brightness(), True), daemon=True).start()
    _start_ui_thread()
    threading.Thread(target=_laptop_key_sync_worker, daemon=True, name="WinLinkFnSync").start()
    threading.Thread(target=_display_power_monitor_worker, daemon=True, name="WinLinkDisplayMon").start()
    threading.Thread(target=mqtt_worker, args=(cfg,), daemon=True).start()

    def on_quit(icon, item):
        stop_audio_keepalive()
        stop_remote_input_server()
        if _mqtt_client and _state["mqtt_connected"]:
            _mqtt_client.publish(AVAIL_TOPIC, "offline", qos=1, retain=True)
            time.sleep(0.15)
        _stop_event.set()
        _ui_queue.put("quit")
        try:
            icon.stop()
        except Exception:
            pass
        os._exit(0)

    menu = pystray.Menu(
        pystray.MenuItem("Otwórz panel WinLink", lambda i, it: open_slider_popup(), default=True),
        pystray.MenuItem(
            "Auto jasność (Włącz / Wyłącz)",
            lambda i, it: threading.Thread(target=toggle_auto_brightness, daemon=True).start(),
            checked=lambda item: _state["auto_brightness"],
        ),
        pystray.MenuItem(
            "Synchro Ambient (podświetlenie)",
            lambda i, it: threading.Thread(target=toggle_lg32_sync, daemon=True).start(),
            checked=lambda item: _state["lg32_sync"],
        ),
        pystray.MenuItem(
            "Synchro klawiszy jasności laptopa (Fn)",
            lambda i, it: threading.Thread(target=toggle_sync_laptop_keys, daemon=True).start(),
            checked=lambda item: bool(_cfg.get("sync_laptop_keys", True)),
        ),
        pystray.MenuItem("⚙ Ustawienia (MQTT / Monitory)...", lambda i, it: open_settings_window()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("⏯ Play / Pauza", lambda i, it: threading.Thread(target=send_media_key, args=(VK_MEDIA_PLAY_PAUSE,), daemon=True).start()),
        pystray.MenuItem("⏭ Następny utwór", lambda i, it: threading.Thread(target=send_media_key, args=(VK_MEDIA_NEXT_TRACK,), daemon=True).start()),
        pystray.MenuItem("⏮ Poprzedni utwór", lambda i, it: threading.Thread(target=send_media_key, args=(VK_MEDIA_PREV_TRACK,), daemon=True).start()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Jasność 20%", lambda i, it: threading.Thread(target=set_brightness_target, args=("all", 20), daemon=True).start()),
        pystray.MenuItem("Jasność 50%", lambda i, it: threading.Thread(target=set_brightness_target, args=("all", 50), daemon=True).start()),
        pystray.MenuItem("Jasność 80%", lambda i, it: threading.Thread(target=set_brightness_target, args=("all", 80), daemon=True).start()),
        pystray.MenuItem("Jasność 100%", lambda i, it: threading.Thread(target=set_brightness_target, args=("all", 100), daemon=True).start()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Wycisz / Odcisz", lambda i, it: threading.Thread(target=set_mute, args=(not _state["muted"],), daemon=True).start()),
        pystray.MenuItem("Wygaś ekrany (PC online)", lambda i, it: threading.Thread(target=screen_off, daemon=True).start()),
        pystray.MenuItem("Zablokuj ekran (Win+L)", lambda i, it: threading.Thread(target=lock_screen, daemon=True).start()),
        pystray.MenuItem("Uśpij komputer (Modern Standby S0)", lambda i, it: threading.Thread(target=suspend_pc, args=(False,), daemon=True).start()),
        pystray.MenuItem("Hibernuj (shutdown /h — S4)", lambda i, it: threading.Thread(target=suspend_pc, args=(True,), daemon=True).start()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Zakończ WinLink", on_quit),
    )

    bri = _state["bri_ext"] if _state["has_ext"] else _state["bri_all"]
    _tray_icon = pystray.Icon(
        "WinLink",
        make_tray_image(bri, False, _state["auto_brightness"], _state["lg32_sync"]),
        f"WinLink ({HOSTNAME})",
        menu,
    )

    def _on_tray_ready(icon):
        _patch_tray_hover_tracking(icon)
        icon.visible = True
        update_tray_icon()
        _start_tray_scroll_hook()
        log.info("System tray icon is now VISIBLE (hwnd=%s)", getattr(icon, "_hwnd", None))

    _tray_icon.run(setup=_on_tray_ready)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Live 432x240 LCD screen preview & remote button controller for the SUVCON (JieLi DV17) dashcam.

Uses zero external Python packages (stdlib only) + our volatile-RAM UX bridge (`--ux-bridge`):
  * Reads live fb0 (432x240 OSD8 UI layer) and optional fb1 (live video YUV420 layer) via FD 07
    at 32 KiB bulk chunks (~7-10 ms/frame, 15-30 FPS!).
  * Sends remote button presses via FD 55 <key_val> <key_ev> (4-byte ACK).
  * Serves a crisp, zero-dependency live web UI at http://127.0.0.1:8765 with clickable dashcam
    buttons, full keyboard shortcuts, layer toggles, and PNG snapshot download.

Usage:
  sudo python3 tools/jl_screen_preview.py                    # launch live preview server on :8765
  sudo python3 tools/jl_screen_preview.py --port 8765        # custom port
  sudo python3 tools/jl_screen_preview.py --snap screen.png  # single snapshot to PNG
  sudo python3 tools/jl_screen_preview.py --key MODE         # send one remote key press
"""
import argparse
import ctypes
import fcntl
import http.server
import json
import os
import socketserver
import struct
import sys
import threading
import time
import urllib.parse
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jl_flash_backup as fb  # noqa: E402
import jl_ram_probe as rp     # noqa: E402

W, H = 432, 240
FB0_PTR_ADDR = 0x04432E44
FB1_PTR_ADDR = 0x04432A48
USB_STATE_ADDR = 0x044295C0
MSD_EN_ADDR = 0x0442B150
SAVED_USB_ADDR = 0x040217F0
BL_SLEEP_ADDR = 0x04428CD1
CUR_APP_HEAD_ADDR = 0x040C3D5C

KEYS = {
    "OK":        (0x0D, 0),
    "LONG_OK":   (0x0D, 1),
    "USB_MENU":  (0x0D, 1),
    "MENU":      (0x0F, 0),
    "MODE":      (0x10, 0),
    "UP":        (0x26, 0),
    "LONG_UP":   (0x26, 1),
    "DOWN":      (0x28, 0),
    "POWER":     (0x0C, 0),
}


def load_menu_palettes(menu_res_path: str):
    """Load all 256-color BGRA palettes from unpacked menu.res (RU21)."""
    with open(menu_res_path, "rb") as f:
        m = f.read()
    count = struct.unpack_from("<I", m, 8)[0]
    pals = {}
    for i in range(count):
        pid, poff = struct.unpack_from("<II", m, 16 + i * 8)
        loff, llen = struct.unpack_from("<II", m, poff + 0x1C)
        lut = m[loff : loff + llen]
        # Build fast 256-entry (R, G, B, A) table; index 0 (165, 170, 85) is JieLi OSD8 hardware transparent key!
        rgba = []
        for idx in range(256):
            if idx == 0:
                rgba.append((0, 0, 0, 0))
            elif idx * 4 + 4 <= len(lut):
                b0, b1, b2, _ = lut[idx * 4 : idx * 4 + 4]
                if pid == 4 and idx == 1 and (b0, b1, b2) == (107, 107, 107):
                    # Mass Storage/PC Camera icon uses index 1 as opaque gray on menu, transparent on icon screen
                    rgba.append((b2, b1, b0, 255))
                else:
                    rgba.append((b2, b1, b0, 255))
            else:
                rgba.append((0, 0, 0, 255))
        pals[pid] = rgba
    return pals


def encode_png_rgba(w: int, h: int, rgba: bytes) -> bytes:
    """Pure-Python minimal RGBA PNG encoder (no Pillow needed)."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = bytearray()
    stride = w * 4
    for y in range(h):
        raw.append(0)
        raw += rgba[y * stride : (y + 1) * stride]
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 1))
        + chunk(b"IEND", b"")
    )


class DashcamBridge:
    """Thread-safe high-speed FD 07 / FD 55 interface to live dashcam SDRAM."""

    def __init__(self, menu_res_path: str):
        self.lock = threading.Lock()
        self.pals = load_menu_palettes(menu_res_path)
        self.sc = None
        self.dev_path = None
        self.connect()

    def connect(self):
        self.dev_path = rp.find_target_disk()
        self.sc = rp.ReadOnlyRamScsi(self.dev_path)
        inq = self.sc.inquiry()
        if inq[0] != "DV17":
            raise RuntimeError(f"Unexpected INQUIRY: {inq}")

    def close(self):
        if self.sc:
            self.sc.close()
            self.sc = None

    def fast_read(self, addr: int, size: int) -> bytes:
        if addr < rp.SDRAM_MIN or addr + size > rp.SDRAM_MAX:
            raise PermissionError(f"Non-SDRAM read blocked: 0x{addr:08x}")
        out = bytearray()
        for off in range(0, size, 32768):
            n = min(32768, size - off)
            out += self.sc.vendor_in(0xFD07, (addr + off).to_bytes(4, "big") + n.to_bytes(2, "big"), n)
        return bytes(out)

    def send_key(self, key_val: int, key_ev: int = 0) -> bytes:
        with self.lock:
            cdb = bytes([0xFD, 0x55, key_val & 0xFF, key_ev & 0xFF]) + b"\xff" * 12
            cdb_buf = ctypes.create_string_buffer(cdb, 16)
            data_buf = ctypes.create_string_buffer(4)
            sense = ctypes.create_string_buffer(32)
            h = fb.SgIoHdr()
            h.interface_id = ord("S")
            h.dxfer_direction = fb.SG_DXFER_FROM_DEV
            h.cmd_len = 16
            h.mx_sb_len = 32
            h.dxfer_len = 4
            h.dxferp = ctypes.addressof(data_buf)
            h.cmdp = ctypes.addressof(cdb_buf)
            h.sbp = ctypes.addressof(sense)
            h.timeout = 5000
            fcntl.ioctl(self.sc.fd, fb.SG_IO, h)
            if (h.info & 1) or h.status or h.host_status or h.driver_status:
                raise fb.ScsiError(
                    f"FD 55 failed: status=0x{h.status:02x} host=0x{h.host_status:x} "
                    f"sense={sense.raw[:h.sb_len_wr].hex(' ')}"
                )
            return data_buf.raw[:4]

    def read_status(self) -> dict:
        with self.lock:
            return self._read_status_unlocked()

    def _read_status_unlocked(self) -> dict:
        usb_st = self.fast_read(USB_STATE_ADDR, 2)
        msd_en = self.fast_read(MSD_EN_ADDR, 1)[0]
        saved = struct.unpack_from("<I", self.fast_read(SAVED_USB_ADDR, 4), 0)[0]
        bl_sleep = self.fast_read(BL_SLEEP_ADDR, 1)[0]
        # Read active app name from app_core head @ 0x040c3d5c
        app_name = "unknown"
        try:
            node = struct.unpack_from("<I", self.fast_read(CUR_APP_HEAD_ADDR, 4), 0)[0]
            if rp.SDRAM_MIN <= node < rp.SDRAM_MAX and node != CUR_APP_HEAD_ADDR:
                # app = node - 0x10; name_ptr = [app + 0x0c] = [node - 4]
                name_ptr = struct.unpack_from("<I", self.fast_read(node - 4, 4), 0)[0]
                if 0x04070000 <= name_ptr < 0x040A0000:
                    raw = self.fast_read(name_ptr, 24)
                    app_name = raw.split(b"\x00", 1)[0].decode("ascii", "replace")
        except Exception:
            pass
        return {
            "app": app_name,
            "usb_state": usb_st[0],
            "usb_mode": usb_st[1],
            "msd_disk_enabled": msd_en,
            "bridge_saved": f"0x{saved:08x}",
            "backlight_sleep": bool(bl_sleep),
        }

    def grab_frame_rgba(self, pal_mode: str = "auto", show_video: bool = False):
        """Capture live 432x240 RGBA frame + metadata."""
        t0 = time.time()
        with self.lock:
            st = self._read_status_unlocked()
            fb0_addr = struct.unpack_from("<I", self.fast_read(FB0_PTR_ADDR, 4), 0)[0]
            osd = self.fast_read(fb0_addr, W * H)

            y_plane = None
            if show_video:
                # Read fb1 active YUV420 Y-plane (luma preview; 432x240 = 103 KB)
                fb1_ptrs = struct.unpack_from("<II", self.fast_read(FB1_PTR_ADDR, 8), 0)
                fb1_addr = fb1_ptrs[0]
                if 0x04400000 <= fb1_addr < 0x05F00000 and fb1_addr != fb0_addr:
                    y_plane = self.fast_read(fb1_addr, W * H)

        # Pick palette matching current app
        if pal_mode == "auto":
            app = st["app"]
            if app == "usb_app":
                pid = 3
            elif app == "video_photo":
                pid = 1
            elif app == "video_dec":
                pid = 2
            else:
                pid = 0
        else:
            pid = int(pal_mode)
        lut = self.pals.get(pid, self.pals[0])

        # Fast composite OSD8 over background / live Y-plane
        out = bytearray(W * H * 4)
        if y_plane is not None:
            for i in range(W * H):
                r, g, b, a = lut[osd[i]]
                if a:
                    out[i * 4] = r
                    out[i * 4 + 1] = g
                    out[i * 4 + 2] = b
                    out[i * 4 + 3] = 255
                else:
                    y = y_plane[i]
                    out[i * 4] = y
                    out[i * 4 + 1] = y
                    out[i * 4 + 2] = y
                    out[i * 4 + 3] = 255
        else:
            bg = bytes([18, 22, 28, 255])
            lut_bytes = [bg if a == 0 else bytes([r, g, b, 255]) for (r, g, b, a) in lut]
            # Vectorized join is ~15x faster in pure Python!
            out = b"".join(lut_bytes[b] for b in osd)

        dt_ms = (time.time() - t0) * 1000.0
        st["palette"] = pid
        st["fb0"] = f"0x{fb0_addr:08x}"
        st["ms"] = round(dt_ms, 1)
        return bytes(out), st


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>SUVCON Dashcam Live Preview</title>
<style>
  body { background:#0f1216; color:#e6edf3; font-family:system-ui,-apple-system,sans-serif; margin:0; padding:20px; display:flex; flex-direction:column; align-items:center; gap:14px; }
  h1 { margin:0; font-size:18px; font-weight:600; letter-spacing:0.4px; }
  .frame-wrap { background:#000; border:2px solid #2d3640; border-radius:10px; padding:8px; box-shadow:0 8px 30px rgba(0,0,0,.5); }
  canvas { display:block; width:864px; height:480px; image-rendering:pixelated; background:#12161c; border-radius:4px; }
  .bar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; justify-content:center; max-width:900px; }
  button { background:#1f2731; color:#e6edf3; border:1px solid #384452; border-radius:7px; padding:8px 14px; font-size:13px; font-weight:600; cursor:pointer; }
  button:hover { background:#2b3644; border-color:#58a6ff; }
  button:active { transform:translateY(1px); }
  button.primary { background:#1f6feb; border-color:#388bfd; }
  button.warn { background:#6e3a16; border-color:#d29922; }
  select, label { font-size:13px; color:#b3c0ce; }
  select { background:#1f2731; color:#e6edf3; border:1px solid #384452; border-radius:6px; padding:5px 8px; }
  .status { font-family:ui-monospace,monospace; font-size:12px; color:#8b949e; background:#161b22; border:1px solid #2d3640; padding:6px 12px; border-radius:6px; }
  .keys { font-size:12px; color:#7d8590; }
  kbd { background:#21262d; border:1px solid #30363d; border-radius:4px; padding:1px 5px; font-family:ui-monospace,monospace; color:#c9d1d9; }
</style>
</head>
<body>
  <h1>SUVCON Dashcam — Live 432×240 LCD Mirror &amp; Remote Control</h1>
  <div class="frame-wrap"><canvas id="scr" width="432" height="240"></canvas></div>
  <div class="bar">
    <button onclick="sendKey('UP')">▲ UP</button>
    <button onclick="sendKey('DOWN')">▼ DOWN</button>
    <button class="primary" onclick="sendKey('OK')">● OK / REC</button>
    <button onclick="sendKey('MENU')">☰ MENU</button>
    <button class="primary" onclick="sendKey('MODE')">⇄ MODE (Cycle / Exit USB)</button>
    <button class="warn" onclick="sendKey('USB_MENU')">⏏ USB MENU (Long OK)</button>
    <button onclick="sendKey('POWER')">⏻ Screen</button>
    <button onclick="saveSnap()">📷 Save PNG</button>
  </div>
  <div class="bar">
    <label>Palette:
      <select id="pal">
        <option value="auto" selected>Auto (by app)</option>
        <option value="0">Page 0 (Video/Menu)</option>
        <option value="1">Page 1 (Photo)</option>
        <option value="2">Page 2 (Playback)</option>
        <option value="4">Page 4 (USB)</option>
      </select>
    </label>
    <label><input type="checkbox" id="vid"> Blend fb1 luma (camera video)</label>
    <label><input type="checkbox" id="pause"> Pause stream</label>
  </div>
  <div class="status" id="st">Connecting...</div>
  <div class="keys">
    Keyboard: <kbd>↑</kbd>/<kbd>↓</kbd> Navigate · <kbd>Enter</kbd> OK · <kbd>M</kbd> Menu · <kbd>Tab</kbd> Mode / Exit USB · <kbd>U</kbd> USB Menu · <kbd>P</kbd> Screen On/Off
  </div>
<script>
const cv = document.getElementById('scr');
const ctx = cv.getContext('2d');
const imgData = ctx.createImageData(432, 240);
const stEl = document.getElementById('st');
let frames = 0, lastT = performance.now(), fps = 0;

async function sendKey(name) {
  try {
    await fetch('/key?name=' + encodeURIComponent(name), { method: 'POST' });
  } catch (e) { console.error(e); }
}

function saveSnap() {
  const a = document.createElement('a');
  a.href = cv.toDataURL('image/png');
  a.download = 'dashcam_' + new Date().toISOString().replace(/[:.]/g,'-') + '.png';
  a.click();
}

window.addEventListener('keydown', (e) => {
  const map = {
    'ArrowUp': 'UP', 'w': 'UP', 'W': 'UP',
    'ArrowDown': 'DOWN', 's': 'DOWN', 'S': 'DOWN',
    'Enter': 'OK', ' ': 'OK',
    'm': 'MENU', 'M': 'MENU', 'Escape': 'MENU',
    'Tab': 'MODE',
    'u': 'USB_MENU', 'U': 'USB_MENU',
    'p': 'POWER', 'P': 'POWER',
  };
  if (map[e.key]) { e.preventDefault(); sendKey(map[e.key]); }
});

async function loop() {
  if (!document.getElementById('pause').checked) {
    try {
      const pal = document.getElementById('pal').value;
      const vid = document.getElementById('vid').checked ? '1' : '0';
      const r = await fetch(`/frame.rgba?pal=${pal}&vid=${vid}`);
      if (r.ok) {
        const meta = JSON.parse(r.headers.get('X-Dashcam-Meta') || '{}');
        const buf = new Uint8Array(await r.arrayBuffer());
        if (buf.length === 432 * 240 * 4) {
          imgData.data.set(buf);
          ctx.putImageData(imgData, 0, 0);
          frames++;
          const now = performance.now();
          if (now - lastT >= 1000) {
            fps = (frames * 1000 / (now - lastT)).toFixed(1);
            frames = 0; lastT = now;
          }
          stEl.textContent = `app=${meta.app} | usb_state=${meta.usb_state} | msd_lun=${meta.msd_disk_enabled ? 'PC-DISK' : 'MUTED(cam-owns-SD)'} | pal=${meta.palette} | fb0=${meta.fb0} | ${meta.ms} ms/frame | ${fps} FPS`;
        }
      }
    } catch (e) {
      stEl.textContent = 'USB bridge waiting/reconnecting: ' + e.message;
      await new Promise(r => setTimeout(r, 500));
    }
  }
  setTimeout(loop, 15);
}
loop();
</script>
</body>
</html>
"""


def make_handler(bridge: DashcamBridge):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            if u.path in ("/", "/index.html"):
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/frame.rgba":
                pal = qs.get("pal", ["auto"])[0]
                vid = qs.get("vid", ["0"])[0] == "1"
                try:
                    rgba, meta = bridge.grab_frame_rgba(pal, vid)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Dashcam-Meta", json.dumps(meta))
                    self.send_header("Content-Length", str(len(rgba)))
                    self.end_headers()
                    self.wfile.write(rgba)
                except Exception as e:
                    self.send_error(503, str(e))
            elif u.path == "/status":
                st = bridge.read_status()
                body = json.dumps(st).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            if u.path == "/key":
                name = qs.get("name", [""])[0].upper()
                if name not in KEYS:
                    self.send_error(400, f"Unknown key: {name}")
                    return
                kv, ke = KEYS[name]
                try:
                    ack = bridge.send_key(kv, ke)
                    body = json.dumps({"ok": True, "key": name, "ack": ack.hex()}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as e:
                    self.send_error(503, str(e))
            else:
                self.send_error(404)

    return Handler


class ReusableTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--menu-res", default="work/unpacked/res_res/menu.res")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--snap", default=None, help="Capture a single PNG screenshot and exit")
    ap.add_argument("--pal", default="auto", help="Palette page (auto, 0, 1, 2, 3, 4)")
    ap.add_argument("--video", action="store_true", help="Blend fb1 luma camera video under OSD")
    ap.add_argument("--key", default=None, help=f"Send one remote key ({', '.join(KEYS)}) and exit")
    a = ap.parse_args()

    bridge = DashcamBridge(a.menu_res)
    try:
        if a.key:
            name = a.key.upper()
            if name not in KEYS:
                sys.exit(f"Unknown key {name!r}; choose from {', '.join(KEYS)}")
            kv, ke = KEYS[name]
            ack = bridge.send_key(kv, ke)
            print(f"Sent {name} (val=0x{kv:02x}, ev={ke}) -> ACK {ack.hex()}")
            return

        if a.snap:
            rgba, meta = bridge.grab_frame_rgba(a.pal, a.video)
            png = encode_png_rgba(W, H, rgba)
            with open(a.snap, "wb") as f:
                f.write(png)
            print(f"Saved {a.snap} ({len(png)} B) | {meta}")
            return

        print(f"SUVCON Live Screen Preview listening at http://{a.host}:{a.port}/")
        print(f"Connected to {bridge.dev_path} | Ctrl+C to stop")
        with ReusableTCPServer((a.host, a.port), make_handler(bridge)) as httpd:
            httpd.serve_forever()
    finally:
        bridge.close()


if __name__ == "__main__":
    main()

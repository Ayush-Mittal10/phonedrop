#!/usr/bin/env python3
"""phonedrop — AirDrop-style file and clipboard sharing between a Mac and a phone on the same Wi-Fi.

macOS only: it relies on pbcopy/pbpaste, `open` and Notification Center. Nothing to install on the
phone; Android and iPhone both work through the browser.

Usage:  phonedrop [folder]        (default folder: ~/PhoneDrop)
        phonedrop --setup         (one time: install the HTTPS certificate on the phone)
        phonedrop --help

Prints a QR code. Scan it on the phone to open a page where you can:
  - upload files from the phone  -> they land in the folder on the Mac
  - download any file in the folder -> drop files there on the Mac to send them to the phone
  - send text to the Mac clipboard, or fetch the Mac clipboard onto the phone
A random token in the URL keeps other devices on the network out. Ctrl+C to stop.

Traffic is HTTPS. On first use a private certificate authority (CA) is created in
~/.config/phonedrop; each run issues a fresh certificate for the Mac's current Wi-Fi IP.
The CA carries name constraints limiting it to private-network IPs, so installing it on
the phone cannot let anyone impersonate real websites even if the CA key leaked.
"""
import argparse
import html
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = "1.0.0"
PORT = 8765


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="phonedrop",
        description="AirDrop-style file and clipboard sharing between this Mac and a phone on the same Wi-Fi. "
                    "Prints a QR code; scan it on the phone. Nothing to install on the phone. Ctrl+C to stop.",
        epilog="First time: run `phonedrop --setup` and follow the steps on the phone so the browser trusts "
               "the HTTPS certificate. Files stay on your Wi-Fi; nothing goes through the cloud.")
    p.add_argument("folder", nargs="?", default="~/PhoneDrop",
                   help="folder shared with the phone (default: ~/PhoneDrop, created if missing)")
    p.add_argument("--setup", action="store_true",
                   help="one-time: serve the certificate so the phone can install it, then exit with Ctrl+C")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p.parse_args(argv)


ARGS = parse_args()
SETUP = ARGS.setup
FOLDER = os.path.abspath(os.path.expanduser(ARGS.folder))
TOKEN = secrets.token_urlsafe(8)
CHUNK = 1024 * 1024
CONFIG_DIR = os.path.expanduser("~/.config/phonedrop")
CA_KEY = os.path.join(CONFIG_DIR, "ca.key")
CA_CERT = os.path.join(CONFIG_DIR, "ca.crt")
# Only private LAN IPs may be certified; the bogus DNS subtree blocks every real hostname.
CA_NAME_CONSTRAINTS = ("critical,permitted;IP:192.168.0.0/255.255.0.0,permitted;IP:10.0.0.0/255.0.0.0,"
                       "permitted;IP:172.16.0.0/255.240.0.0,permitted;DNS:phonedrop.invalid")
CA_DAYS = 3650
LEAF_DAYS = 397  # browsers reject longer-lived server certificates
MAX_TEXT_BYTES = 1024 * 1024  # text goes to the clipboard, not disk; anything bigger should be a file
UTF8_ENV = {**os.environ, "LANG": "en_US.UTF-8"}  # pbcopy/pbpaste mangle non-ASCII (e.g. Hindi) without it

SETUP_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>PhoneDrop setup</title>
<style>body{{font-family:-apple-system,system-ui,sans-serif;padding:16px;line-height:1.5}}
a.btn{{display:block;text-align:center;background:#0a84ff;color:#fff;padding:16px;border-radius:12px;text-decoration:none}}</style>
</head><body><h2>PhoneDrop one-time setup</h2>
<a class="btn" href="/{token}/PhoneDrop-CA.crt">1. Download certificate</a>
<p>2. <b>Android:</b> open <b>Settings → Security &amp; privacy → More security settings → Encryption &amp; credentials →
Install a certificate → CA certificate</b> (search Settings for "CA certificate" if the path differs),
tap "Install anyway" and pick <b>PhoneDrop-CA.crt</b> from Downloads.</p>
<p><b>iPhone:</b> tap "Allow" when asked to download a profile, then open <b>Settings → Profile Downloaded → Install</b>.
Finally enable it under <b>Settings → General → About → Certificate Trust Settings</b>.</p>
<p>3. Back on the Mac press Ctrl+C and run <code>phonedrop</code>. The page will now open with a lock.</p>
</body></html>"""

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>PhoneDrop</title>
<style>
body{{font-family:-apple-system,system-ui,sans-serif;margin:0;padding:16px;background:#f5f5f7;color:#111}}
h1{{font-size:20px}} .card{{background:#fff;border-radius:14px;padding:16px;margin-bottom:16px}}
label.btn{{display:block;text-align:center;background:#0a84ff;color:#fff;padding:16px;border-radius:12px;font-size:17px}}
input[type=file]{{display:none}} label.btn.alt{{background:#e5e5ea;color:#111}} a{{color:#0a84ff;text-decoration:none;word-break:break-all}}
li{{padding:10px 0;border-bottom:1px solid #eee;list-style:none;display:flex;justify-content:space-between;gap:8px}}
ul{{padding:0;margin:0}} small{{color:#888;white-space:nowrap}} #status,#tstatus{{margin-top:10px;font-size:14px}}
textarea{{width:100%;box-sizing:border-box;min-height:110px;font:inherit;font-size:16px;padding:10px;
  border:1px solid #ccc;border-radius:10px;background:inherit;color:inherit}}
.row{{display:flex;gap:8px;margin-top:8px}} .row button{{flex:1;padding:14px;border:0;border-radius:12px;font-size:16px;
  background:#0a84ff;color:#fff}} .row button.alt{{background:#e5e5ea;color:#111}}
@media (prefers-color-scheme:dark){{body{{background:#000;color:#eee}}.card{{background:#1c1c1e}}li{{border-color:#333}}
  textarea{{border-color:#444}} .row button.alt,label.btn.alt{{background:#3a3a3c;color:#eee}}}}
</style></head><body>
<h1>PhoneDrop → {folder}</h1>
<div class="card"><label class="btn">Send files to Mac<input id="f" class="pick" type="file" multiple></label>
  <label class="btn alt" style="margin-top:8px">Send a folder<input class="pick" type="file" webkitdirectory></label>
  <div id="status"></div></div>
<div class="card"><b>Text</b>
  <textarea id="t" placeholder="Type or paste text here"></textarea>
  <div class="row"><button id="send">Send to Mac</button><button id="get" class="alt">Get Mac clipboard</button></div>
  <div id="tstatus"></div></div>
<div class="card"><b>On the Mac</b> <a href="" style="float:right">refresh</a><ul>{items}</ul></div>
<script>
const t=document.getElementById('t'), ts=document.getElementById('tstatus');
document.getElementById('send').onclick=async()=>{{
  if(!t.value) return ts.textContent='Nothing to send';
  const r=await fetch('/{token}/text',{{method:'PUT',body:t.value}}).catch(()=>null);
  ts.textContent=r&&r.ok?'Copied to Mac clipboard ✓ — press ⌘V on the Mac':'Failed to send';
}};
document.getElementById('get').onclick=async()=>{{
  const r=await fetch('/{token}/clipboard').catch(()=>null);
  if(!r||!r.ok) return ts.textContent='Failed to get clipboard';
  t.value=await r.text();
  // navigator.clipboard needs a trusted HTTPS page; execCommand works even after "proceed anyway".
  let copied=false;
  try{{await navigator.clipboard.writeText(t.value);copied=true}}catch(e){{t.select();copied=document.execCommand('copy')}}
  ts.textContent=copied?'Copied to phone clipboard ✓':'Got it — long-press the text to copy';
}};
const s=document.getElementById('status');
// Folder picks give "Trip/day1/a.jpg" in webkitRelativePath; hidden files (.DS_Store etc.) are skipped.
for(const input of document.querySelectorAll('input.pick')) input.onchange=async e=>{{
  const files=[...e.target.files].filter(f=>!(f.webkitRelativePath||f.name).split('/').some(p=>p.startsWith('.')));
  for(const [i,f] of files.entries()){{
    const rel=f.webkitRelativePath||f.name;
    await new Promise((ok,fail)=>{{
      const x=new XMLHttpRequest();
      x.open('PUT','/{token}/upload/'+rel.split('/').map(encodeURIComponent).join('/'));
      x.upload.onprogress=p=>s.textContent=`(${{i+1}}/${{files.length}}) ${{rel}}: ${{Math.round(100*p.loaded/p.total)}}%`;
      x.onload=()=>x.status<300?ok():fail(x.responseText); x.onerror=()=>fail('network error');
      x.send(f);
    }}).catch(err=>{{s.textContent='Failed: '+err;throw err}});
  }}
  s.textContent=`Sent ${{files.length}} file(s) ✓`; setTimeout(()=>location.reload(),800);
}};
</script></body></html>"""


# --- Minimal QR encoder (byte mode, error-correction level M, versions 1-10) ---------------------
# Enough for a URL of up to 213 bytes, so the QR code never depends on an external tool.

# Per version: (error-correction codewords per block, [(block count, data codewords per block), ...])
QR_BLOCKS = {
    1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]), 5: (24, [(2, 43)]),
    6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]), 9: (22, [(3, 36), (2, 37)]),
    10: (26, [(4, 43), (1, 44)]),
}
QR_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34],
            7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}

_GF_EXP, _GF_LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i], _GF_LOG[_x] = _x, _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _rs_remainder(data, n_ec):
    """Reed-Solomon error-correction codewords for one block."""
    gen = [1]
    for i in range(n_ec):
        gen = [a ^ (_GF_EXP[_GF_LOG[b] + i] if b else 0)
               for a, b in zip(gen + [0], [0] + gen)]
    rem = [0] * n_ec
    for d in data:
        factor = d ^ rem[0]
        rem = rem[1:] + [0]
        if factor:
            rem = [r ^ _GF_EXP[_GF_LOG[g] + _GF_LOG[factor]] for r, g in zip(rem, gen[1:])]
    return rem


def _bch(value, poly, bits):
    """Append the BCH check bits used by the format and version information."""
    top = poly.bit_length() - 1
    rem = value << top
    for i in range(bits + top - 1, top - 1, -1):
        if rem >> i & 1:
            rem ^= poly << (i - top)
    return value << top | rem


def _qr_codewords(data, version):
    n_ec, groups = QR_BLOCKS[version]
    capacity = sum(count * size for count, size in groups)
    bits = "0100" + format(len(data), "016b" if version >= 10 else "08b")
    bits += "".join(format(b, "08b") for b in data)
    bits += "0" * min(4, capacity * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    words = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    for i in range(capacity - len(words)):
        words.append((0xEC, 0x11)[i % 2])
    blocks, pos = [], 0
    for count, size in groups:
        for _ in range(count):
            blocks.append(words[pos:pos + size])
            pos += size
    ec_blocks = [_rs_remainder(b, n_ec) for b in blocks]
    out = [b[i] for i in range(max(map(len, blocks))) for b in blocks if i < len(b)]
    out += [b[i] for i in range(n_ec) for b in ec_blocks]
    return out


def qr_matrix(text):
    """Return the QR symbol for `text` as a list of rows of booleans (True = dark module)."""
    data = text.encode()
    version = next((v for v, (_, g) in QR_BLOCKS.items()
                    if 8 * sum(c * s for c, s in g) >= 4 + (16 if v >= 10 else 8) + 8 * len(data)), None)
    if version is None:
        raise ValueError("text too long for the embedded QR encoder")
    size = version * 4 + 17
    grid = [[None] * size for _ in range(size)]  # None = free for data

    def put(r, c, dark):
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = dark

    for r0, c0 in ((0, 0), (0, size - 7), (size - 7, 0)):  # finders with separators
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                ring = max(abs(dr - 3), abs(dc - 3))
                put(r0 + dr, c0 + dc, ring in (0, 1, 3))
    centres = QR_ALIGN[version]
    for r in centres:
        for c in centres:
            if grid[r][c] is None:
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        put(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)
    for i in range(8, size - 8):  # timing
        grid[6][i] = grid[i][6] = i % 2 == 0
    grid[size - 8][8] = True  # dark module
    fmt_cells = [(8, c) for c in (0, 1, 2, 3, 4, 5, 7, 8)] + [(r, 8) for r in (7, 5, 4, 3, 2, 1, 0)]
    fmt_cells += [(size - 1 - i, 8) for i in range(7)] + [(8, size - 8 + i) for i in range(8)]
    for r, c in fmt_cells:
        grid[r][c] = False  # reserved; filled in once the mask is chosen
    if version >= 7:
        info = _bch(version, 0x1F25, 6)
        for i in range(18):
            bit = info >> i & 1
            grid[i // 3][size - 11 + i % 3] = bit
            grid[size - 11 + i % 3][i // 3] = bit

    function = [[cell is not None for cell in row] for row in grid]
    bits = iter(bit for w in _qr_codewords(data, version) for bit in format(w, "08b"))
    col, upward = size - 1, True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for c in (col, col - 1):
                if grid[r][c] is None:
                    grid[r][c] = next(bits, "0") == "1"
        col -= 2
        upward = not upward

    masks = [lambda r, c: (r + c) % 2 == 0, lambda r, c: r % 2 == 0, lambda r, c: c % 3 == 0,
             lambda r, c: (r + c) % 3 == 0, lambda r, c: (r // 2 + c // 3) % 2 == 0,
             lambda r, c: r * c % 2 + r * c % 3 == 0, lambda r, c: (r * c % 2 + r * c % 3) % 2 == 0,
             lambda r, c: ((r + c) % 2 + r * c % 3) % 2 == 0]
    def apply(mask_id):
        fmt = _bch(0b00 << 3 | mask_id, 0x537, 5) ^ 0x5412  # level M = 00
        m = [[grid[r][c] ^ (not function[r][c] and masks[mask_id](r, c)) for c in range(size)] for r in range(size)]
        for i, (r, c) in enumerate(fmt_cells):
            m[r][c] = bool(fmt >> (14 - i % 15) & 1)
        return m

    def penalty(m):
        score = 0
        for lines in (m, list(zip(*m))):
            for line in lines:
                run, prev = 0, None
                for v in list(line) + [None]:
                    if v == prev:
                        run += 1
                    else:
                        score += run - 2 if run >= 5 else 0
                        run, prev = 1, v
                s = "".join("1" if v else "0" for v in line)
                score += 40 * (s.count("10111010000") + s.count("00001011101"))
        for r in range(size - 1):
            for c in range(size - 1):
                if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                    score += 3
        dark = sum(map(sum, m))
        score += 10 * (abs(dark * 100 // (size * size) - 50) // 5)
        return score

    return min((apply(i) for i in range(8)), key=penalty)


def qr_text(text, margin=2):
    """Render a QR symbol with half-block characters, two module rows per line, like `qrencode -t ANSIUTF8`."""
    m = qr_matrix(text)
    size = len(m) + 2 * margin
    rows = [[False] * size for _ in range(margin)]
    rows += [[False] * margin + row + [False] * margin for row in m]
    rows += [[False] * size for _ in range(margin)]
    if len(rows) % 2:
        rows.append([False] * size)
    glyph = {(False, False): "█", (False, True): "▀", (True, False): "▄", (True, True): " "}
    return "\n".join("\033[40;37;1m" + "".join(glyph[top, bottom] for top, bottom in zip(rows[i], rows[i + 1])) + "\033[0m"
                     for i in range(0, len(rows), 2))



def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def safe_relative_path(rel):
    """'Trip/day1/a.jpg' -> its path under FOLDER, or None if any part is empty, '..' or hidden."""
    parts = rel.split("/")
    if not parts or any(not p or p.startswith(".") or "\\" in p for p in parts):
        return None
    return os.path.join(FOLDER, *parts)


def unique_path(path):
    """Avoid overwriting: photo.jpg -> photo (1).jpg."""
    base, ext = os.path.splitext(path)
    candidate, i = path, 1
    while os.path.exists(candidate):
        candidate, i = f"{base} ({i}){ext}", i + 1
    return candidate


class ChunkedWriter:
    """File-like wrapper that frames every write as an HTTP/1.1 chunk."""

    def __init__(self, out):
        self.out = out

    def write(self, data):
        if data:
            self.out.write(b"%x\r\n%s\r\n" % (len(data), bytes(data)))
        return len(data)

    def flush(self):
        self.out.flush()


def stream_zip(folder, out):
    """Write `folder` as a zip straight to `out` while reading it, so huge folders need no temp file.
    Stored, not compressed: photos/videos don't shrink and compressing would only slow the transfer."""
    parent = os.path.dirname(folder)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        for root, dirs, files in os.walk(folder):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(files):
                path = os.path.join(root, name)
                if not name.startswith(".") and not os.path.islink(path):
                    zf.write(path, os.path.relpath(path, parent))


class Handler(BaseHTTPRequestHandler):
    def _authorized_rest(self):
        parts = urllib.parse.urlparse(self.path).path.split("/", 2)
        if len(parts) < 2 or parts[1] != TOKEN:
            self.send_error(403)
            return None
        return urllib.parse.unquote(parts[2]) if len(parts) > 2 else ""

    def do_GET(self):
        rest = self._authorized_rest()
        if rest is None:
            return
        if SETUP:
            return self._serve_setup(rest)
        if rest == "clipboard":
            body = subprocess.run(["pbpaste"], capture_output=True, env=UTF8_ENV).stdout
            print("  → sent Mac clipboard", flush=True)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if rest.startswith("file/"):
            path = os.path.join(FOLDER, os.path.basename(rest[5:]))
            if not os.path.isfile(path):
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.path.getsize(path)))
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" + urllib.parse.quote(os.path.basename(path)))
            self.end_headers()
            with open(path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, CHUNK)
            return
        if rest.startswith("zip/"):
            name = os.path.basename(rest[4:].rstrip("/"))
            folder = os.path.join(FOLDER, name)
            if name in ("", ".", "..") or not os.path.isdir(folder) or os.path.islink(folder):
                return self.send_error(404)
            # The zip's size is unknown until it's built, so send it chunked (HTTP/1.1): the explicit
            # end marker lets the browser tell a complete download from a dropped connection.
            self.protocol_version = "HTTP/1.1"
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" + urllib.parse.quote(os.path.basename(folder) + ".zip"))
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            stream_zip(folder, ChunkedWriter(self.wfile))
            self.wfile.write(b"0\r\n\r\n")
            print(f"  → sent folder {os.path.basename(folder)}", flush=True)
            return
        names = sorted((n for n in os.listdir(FOLDER) if not n.startswith(".")
                        and not os.path.islink(os.path.join(FOLDER, n))),
                       key=lambda n: -os.path.getmtime(os.path.join(FOLDER, n)))
        items = "".join(
            f'<li><a href="/{TOKEN}/zip/{urllib.parse.quote(n)}">📁 {html.escape(n)}</a><small>folder · zip</small></li>'
            if os.path.isdir(os.path.join(FOLDER, n)) else
            f'<li><a href="/{TOKEN}/file/{urllib.parse.quote(n)}">{html.escape(n)}</a>'
            f'<small>{human(os.path.getsize(os.path.join(FOLDER, n)))}</small></li>' for n in names
        ) or "<li><small>Empty — drop files or folders into the folder on the Mac</small></li>"
        body = PAGE.format(folder=html.escape(os.path.basename(FOLDER)), items=items, token=TOKEN).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_setup(self, rest):
        if rest == "PhoneDrop-CA.crt":
            with open(CA_CERT, "rb") as f:
                body = f.read()
            ctype, disposition = "application/x-x509-ca-cert", 'attachment; filename="PhoneDrop-CA.crt"'
        else:
            body, ctype, disposition = SETUP_PAGE.format(token=TOKEN).encode(), "text/html; charset=utf-8", None
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):
        rest = self._authorized_rest()
        if rest is None:
            return
        if SETUP:
            return self.send_error(403, "uploads are disabled in setup mode")
        if rest == "text":
            return self._receive_text()
        target = safe_relative_path(rest[len("upload/"):]) if rest.startswith("upload/") else None
        if not target:
            return self.send_error(400, "bad filename")
        remaining = int(self.headers.get("Content-Length", 0))
        path = unique_path(target)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            while remaining:
                chunk = self.rfile.read(min(CHUNK, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        if remaining:
            os.remove(path)
            return self.send_error(400, "upload interrupted")
        print(f"  ← received {os.path.relpath(path, FOLDER)}", flush=True)
        self.send_response(201)
        self.end_headers()

    def _receive_text(self):
        """Put text sent from the phone on the Mac clipboard and show a notification."""
        length = int(self.headers.get("Content-Length", 0))
        if length > MAX_TEXT_BYTES:
            return self.send_error(413, "text too long; send it as a file")
        text = self.rfile.read(length)
        subprocess.run(["pbcopy"], input=text, env=UTF8_ENV, check=True)
        preview = text.decode("utf-8", "replace").strip().replace("\n", " ")[:80]
        print(f"  ← text copied to clipboard: {preview}", flush=True)
        # Text passed as an argument, never spliced into the script, so quotes in it can't run AppleScript.
        subprocess.run(["osascript", "-e", "on run argv", "-e",
                        'display notification (item 1 of argv) with title "PhoneDrop" subtitle "Copied to clipboard"',
                        "-e", "end run", preview or " "], capture_output=True)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packets sent; just picks the LAN interface
        return s.getsockname()[0]
    finally:
        s.close()


def openssl(*args):
    """Run openssl; returns stdout. Works with both macOS's built-in LibreSSL and Homebrew's OpenSSL."""
    return subprocess.run(["openssl", *args], check=True, capture_output=True, text=True).stdout


def new_ec_key(path):
    # `ecparam -genkey` writes a named-curve key on both openssl flavours; LibreSSL's
    # `req -newkey ec -pkeyopt ...` writes explicit curve parameters, which strict verifiers reject.
    openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", path)


def ensure_ca():
    """Create the private CA once; its key never leaves this Mac (mode 600)."""
    if os.path.exists(CA_CERT) and os.path.exists(CA_KEY):
        return
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    old_umask = os.umask(0o077)
    try:
        new_ec_key(CA_KEY)
        openssl("req", "-x509", "-new", "-key", CA_KEY, "-out", CA_CERT, "-days", str(CA_DAYS), "-sha256",
                "-subj", "/CN=PhoneDrop local CA",
                "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-addext", "subjectKeyIdentifier=hash",  # LibreSSL omits it unless asked
                "-addext", f"nameConstraints={CA_NAME_CONSTRAINTS}")
    finally:
        os.umask(old_umask)


def authority_key_identifier_der():
    """The CA's Subject Key Identifier wrapped as an AKI extension value, e.g. 'DER:30:16:80:14:48:09:...'.
    Built by hand because LibreSSL can't derive `authorityKeyIdentifier=keyid:always` when signing."""
    text = openssl("x509", "-in", CA_CERT, "-noout", "-text")
    lines = text.splitlines()
    ski_hex = next(lines[i + 1] for i, line in enumerate(lines) if "Subject Key Identifier" in line).strip()
    keyid = bytes.fromhex(ski_hex.replace(":", ""))
    der = bytes([0x30, len(keyid) + 2, 0x80, len(keyid)]) + keyid  # SEQUENCE { [0] keyIdentifier }
    return "DER:" + ":".join(f"{b:02X}" for b in der)


def issue_server_cert(ip, workdir):
    """Issue a short-lived certificate for this run's IP, signed by the CA. Returns (cert, key) paths."""
    key, csr, cert, ext = (os.path.join(workdir, n) for n in ("server.key", "server.csr", "server.crt", "ext.cnf"))
    with open(ext, "w") as f:
        # The AKI links the cert to the CA (strict verifiers such as Android's require it). The IP lives
        # only in the SAN: a CN of "192.168.x.y" would be read as a hostname and fail the CA's DNS constraint.
        f.write(f"subjectAltName=critical,IP:{ip}\nbasicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
                f"subjectKeyIdentifier=hash\nauthorityKeyIdentifier={authority_key_identifier_der()}\n")
    new_ec_key(key)
    openssl("req", "-new", "-key", key, "-out", csr, "-subj", "/O=PhoneDrop")
    openssl("x509", "-req", "-in", csr, "-CA", CA_CERT, "-CAkey", CA_KEY,
            "-set_serial", str(secrets.randbits(127)), "-out", cert,
            "-days", str(LEAF_DAYS), "-sha256", "-extfile", ext)
    return cert, key


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # A phone that doesn't trust the cert yet aborts the TLS handshake; that's not worth a traceback.
        if not isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError)):
            super().handle_error(request, client_address)


def main():
    ensure_ca()
    ip = lan_ip()
    for port in range(PORT, PORT + 20):  # another phonedrop may already hold the default port
        try:
            server = QuietServer(("0.0.0.0", port), Handler)
            break
        except OSError:
            continue
    else:
        sys.exit(f"No free port in {PORT}-{PORT + 19}")
    if SETUP:
        # Plain HTTP on purpose: the phone can't verify HTTPS until it has this certificate.
        url = f"http://{ip}:{port}/{TOKEN}/"
    else:
        os.makedirs(FOLDER, exist_ok=True)
        with tempfile.TemporaryDirectory() as workdir:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(*issue_server_cert(ip, workdir))
        # Handshake lazily in the request thread so a slow/failing client can't stall accept().
        server.socket = ctx.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        url = f"https://{ip}:{port}/{TOKEN}/"
    print(qr_text(url))
    print(f"\n  Scan the QR (or open {url}) on your phone — same Wi-Fi.")
    if SETUP:
        print("  Follow the steps on the phone to install the certificate, then Ctrl+C.\n", flush=True)
    else:
        print(f"  Folder: {FOLDER}   (Ctrl+C to stop)")
        print("  Browser warns about the certificate? Run `phonedrop --setup` once.\n", flush=True)
        subprocess.run(["open", FOLDER])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopped.")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Ferrite OS vs Linux Userland Benchmark Gauntlet.

Self-contained, zero-third-party-dependency benchmark suite measuring:
  1. Helium browser fresh-profile startup, local DOM/CSS/JS/Canvas/rAF, 5-page nav, & web nav (via CDP)
  2. OBS Studio fresh-profile launch milestones, steady-state interactive idle, & clean teardown
  3. All-core interactive media encode (ffmpeg 1080p60 x264) + concurrent 10ms scheduler jitter
  4. All-core C library build (zstd 1.5.7 via gcc + make -jN and -j1) + scheduler jitter
  5. Full & incremental Rust build (ferrite kernel via cargo build --release --offline) + scheduler jitter

Run identically on Arch Linux and bare-metal Ferrite OS, then compare:
  ./gauntlet.py --compare results/baseline-linux.json results/ferrite-baremetal.json
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import math
import os
import platform
import re
import resource
import shutil
import signal
import socket
import socketserver
import statistics
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent.parent
CACHE_DIR = ROOT / "cache"
RESULTS_DIR = ROOT / "results"
ZSTD_TARBALL = CACHE_DIR / "zstd-1.5.7.tar.gz"


# ---------------------------------------------------------------------------
# Helpers: system info, /proc sampling, rusage, concurrent scheduler jitter
# ---------------------------------------------------------------------------

def sys_info() -> dict[str, Any]:
    uname = os.uname()
    cpu_model = "unknown"
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    mem_total_mb = 0
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                mem_total_mb = int(line.split()[1]) // 1024
                break
    except OSError:
        pass

    def cmd_ver(cmd: list[str]) -> str:
        try:
            out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=5)
            return out.strip().splitlines()[0] if out.strip() else "unknown"
        except Exception:
            return "missing"

    cargo_bin = str(Path.home() / ".cargo/bin/rustc")
    if not os.path.exists(cargo_bin):
        cargo_bin = "rustc"

    return {
        "sysname": uname.sysname,
        "nodename": uname.nodename,
        "release": uname.release,
        "version": uname.version,
        "machine": uname.machine,
        "ncpu": os.cpu_count() or 1,
        "cpu_model": cpu_model,
        "mem_total_mb": mem_total_mb,
        "wayland_display": os.environ.get("WAYLAND_DISPLAY", ""),
        "session_type": os.environ.get("XDG_SESSION_TYPE", ""),
        "gcc": cmd_ver(["gcc", "--version"]),
        "rustc": cmd_ver([cargo_bin, "--version"]),
        "helium": cmd_ver(["/usr/bin/helium-browser", "--version"]),
        "obs": cmd_ver(["/usr/bin/obs", "--version"]),
        "ffmpeg": cmd_ver(["/usr/bin/ffmpeg", "-version"]),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


def percentile(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = (len(s) - 1) * (p / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


class JitterProbe:
    """Measures interactive 10ms timer wakeup overrun under background load."""

    def __init__(self, interval_s: float = 0.010):
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._samples_ms: list[float] = []
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._samples_ms.clear()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        nxt = time.perf_counter() + self.interval_s
        while not self._stop.is_set():
            now = time.perf_counter()
            rem = nxt - now
            if rem > 0:
                time.sleep(rem)
            woke = time.perf_counter()
            overrun_ms = max(0.0, (woke - nxt) * 1000.0)
            self._samples_ms.append(overrun_ms)
            nxt = woke + self.interval_s

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        s = self._samples_ms
        if not s:
            return {"samples": 0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0, "stalls_gt25ms": 0}
        return {
            "samples": len(s),
            "p50_ms": round(percentile(s, 50), 3),
            "p95_ms": round(percentile(s, 95), 3),
            "p99_ms": round(percentile(s, 99), 3),
            "max_ms": round(max(s), 3),
            "stalls_gt25ms": sum(1 for x in s if x > 25.0),
        }


def collect_proc_tree(root_pid: int) -> dict[str, Any]:
    """Sum RSS, threads, context switches, and CPU ticks for root_pid + descendants."""
    children_map: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return {"procs": 0, "threads": 0, "rss_mib": 0.0, "utime_s": 0.0, "stime_s": 0.0, "vol_ctx": 0, "invol_ctx": 0}

    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            rp = stat.rfind(")")
            fields = stat[rp + 2:].split()
            ppid = int(fields[1])
            children_map.setdefault(ppid, []).append(pid)
        except Exception:
            continue

    pids = []
    stack = [root_pid]
    seen = set()
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        if os.path.exists(f"/proc/{p}"):
            pids.append(p)
            stack.extend(children_map.get(p, []))

    clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
    rss_kb = 0
    threads = 0
    utime = 0.0
    stime = 0.0
    vol_ctx = 0
    invol_ctx = 0

    for pid in pids:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            rp = stat.rfind(")")
            f = stat[rp + 2:].split()
            utime += int(f[11]) / clk_tck
            stime += int(f[12]) / clk_tck
            threads += int(f[17])
        except Exception:
            pass
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    rss_kb += int(line.split()[1])
                elif line.startswith("voluntary_ctxt_switches:"):
                    vol_ctx += int(line.split()[1])
                elif line.startswith("nonvoluntary_ctxt_switches:"):
                    invol_ctx += int(line.split()[1])
        except Exception:
            pass

    return {
        "procs": len(pids),
        "threads": threads,
        "rss_mib": round(rss_kb / 1024.0, 2),
        "utime_s": round(utime, 3),
        "stime_s": round(stime, 3),
        "vol_ctx": vol_ctx,
        "invol_ctx": invol_ctx,
    }


def run_timed_cmd(
    cmd: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    probe_jitter: bool = True,
) -> dict[str, Any]:
    """Run a command and measure exact wall time, rusage (wait4), and scheduler jitter."""
    probe = JitterProbe(0.010)
    if probe_jitter:
        probe.start()

    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    # Read stdout/stderr on helper threads so pipe never blocks
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def drain(stream, bucket):
        while True:
            b = stream.read(65536)
            if not b:
                break
            bucket.append(b)

    t_out = threading.Thread(target=drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    _, status, ru = os.wait4(proc.pid, 0)
    wall_s = time.perf_counter() - t0
    t_out.join(timeout=5)
    t_err.join(timeout=5)
    jitter = probe.stop() if probe_jitter else None

    rc = os.waitstatus_to_exitcode(status)
    if rc != 0:
        err_tail = b"".join(err_chunks).decode("utf-8", errors="replace")[-1500:]
        out_tail = b"".join(out_chunks).decode("utf-8", errors="replace")[-1500:]
        raise RuntimeError(f"Command failed (rc={rc}): {' '.join(cmd)}\nSTDOUT:\n{out_tail}\nSTDERR:\n{err_tail}")

    user_s = ru.ru_utime
    sys_s = ru.ru_stime
    total_cpu = user_s + sys_s
    res = {
        "wall_s": round(wall_s, 4),
        "user_s": round(user_s, 4),
        "sys_s": round(sys_s, 4),
        "sys_pct": round((sys_s / total_cpu * 100.0) if total_cpu > 0 else 0.0, 2),
        "parallelism": round((total_cpu / wall_s) if wall_s > 0 else 0.0, 2),
        "max_rss_mib": round(ru.ru_maxrss / 1024.0, 2),
        "minflt": ru.ru_minflt,
        "majflt": ru.ru_majflt,
        "nvcsw": ru.ru_nvcsw,
        "nivcsw": ru.ru_nivcsw,
    }
    if jitter is not None:
        res["jitter"] = jitter
    res["_stderr"] = b"".join(err_chunks).decode("utf-8", errors="replace")
    res["_stdout"] = b"".join(out_chunks).decode("utf-8", errors="replace")
    return res


# ---------------------------------------------------------------------------
# Minimal RFC 6455 WebSocket Client (stdlib-only) for Helium CDP
# ---------------------------------------------------------------------------

class MiniCDP:
    def __init__(self, ws_url: str, timeout: float = 20.0):
        m = re.match(r"^ws://([^:/]+):(\d+)(/.*)$", ws_url)
        if not m:
            raise ValueError(f"Unsupported ws url: {ws_url}")
        host, port_s, path = m.group(1), int(m.group(2)), m.group(3)
        self.sock = socket.create_connection((host, port_s), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port_s}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("WebSocket handshake closed")
            buf += chunk
        header, rest = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in header.split(b"\r\n", 1)[0]:
            raise RuntimeError(f"WebSocket handshake failed: {header!r}")
        self._buf = bytearray(rest)
        self._next_id = 1
        self._events: list[dict[str, Any]] = []

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_msg(self) -> dict[str, Any]:
        chunks: list[bytes] = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            data = self._read_exact(length)
            if mask:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x9:  # ping -> pong
                self.sock.sendall(bytes([0x8A, 0x80]) + b"\x00\x00\x00\x00")
                continue
            if opcode == 0x8:
                raise EOFError("WebSocket close frame")
            chunks.append(data)
            if fin:
                break
        return json.loads(b"".join(chunks).decode("utf-8"))

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        cid = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"id": cid, "method": method}
        if params:
            msg["params"] = params
        self._send_text(json.dumps(msg))
        while True:
            m = self._recv_msg()
            if m.get("id") == cid:
                if "error" in m:
                    raise RuntimeError(f"CDP {method} error: {m['error']}")
                return m.get("result", {})
            if "method" in m:
                self._events.append(m)

    def drain_events(self) -> None:
        self._events.clear()

    def wait_event(self, event_name: str, timeout: float = 20.0) -> dict[str, Any]:
        for i, ev in enumerate(self._events):
            if ev.get("method") == event_name:
                return self._events.pop(i)
        deadline = time.perf_counter() + timeout
        old_t = self.sock.gettimeout()
        try:
            while True:
                rem = deadline - time.perf_counter()
                if rem <= 0:
                    raise TimeoutError(f"Timed out waiting for CDP event {event_name}")
                self.sock.settimeout(rem)
                m = self._recv_msg()
                if m.get("method") == event_name:
                    return m
                if "method" in m:
                    self._events.append(m)
        finally:
            self.sock.settimeout(old_t)


# ---------------------------------------------------------------------------
# Deterministic Local Benchmark HTTP Server (for Helium Stage 1)
# ---------------------------------------------------------------------------

def make_dom_heavy_html() -> bytes:
    cards = []
    for i in range(3500):
        hue = (i * 37) % 360
        cards.append(
            f'<div class="card" style="border-left:3px solid hsl({hue},65%,55%)">'
            f'<div class="hdr"><span class="id">#{i:04d}</span>'
            f'<span class="tag">node-{i % 17}</span></div>'
            f'<div class="bar"><div class="fill" style="width:{(i * 19) % 100}%"></div></div>'
            f'<p class="txt">Ferrite benchmark layout cell {i} — flex grid CSS shadow metrics.</p>'
            f'</div>'
        )
    html = f"""<!doctype html><html><head><meta charset="utf-8"><title>Heavy DOM</title>
<style>
  body {{ margin:0; background:#0e1015; color:#eef0f5; font-family:system-ui,sans-serif; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(190px,1fr)); gap:10px; padding:16px; }}
  .card {{ background:#161922; border-radius:10px; padding:10px; box-shadow:0 2px 8px rgba(0,0,0,.35); }}
  .hdr {{ display:flex; justify-content:space-between; font-size:12px; color:#9ba0ac; margin-bottom:6px; }}
  .bar {{ height:6px; background:#232734; border-radius:3px; overflow:hidden; margin-bottom:6px; }}
  .fill {{ height:100%; background:linear-gradient(90deg,#5b8def,#9b72ff); }}
  .txt {{ margin:0; font-size:11.5px; line-height:1.35; color:#c8cdd8; }}
</style></head><body>
<div class="grid" id="g">{"".join(cards)}</div>
<script>
  window.__BENCH_READY = true;
  window.__CARD_COUNT = document.querySelectorAll('.card').length;
</script></body></html>"""
    return html.encode("utf-8")


def make_interactive_raf_html() -> bytes:
    html = """<!doctype html><html><head><meta charset="utf-8"><title>Interactive Canvas & JS</title>
<style>
  body { margin:0; background:#0e1015; color:#eef0f5; font-family:system-ui,sans-serif; display:flex; flex-direction:column; align-items:center; padding:16px; }
  canvas { border-radius:12px; border:1px solid rgba(255,255,255,.12); background:#11141c; }
  #hud { margin-top:10px; font-size:13px; color:#9ba0ac; }
</style></head><body>
<canvas id="c" width="1120" height="620"></canvas>
<div id="hud">Running interactive benchmark...</div>
<script>
window.runInteractiveBench = function() {
  return new Promise(resolve => {
    // 1. CPU/JS compute pass: 250k Float64Array sort + trig reduction
    const tJs0 = performance.now();
    const N = 250000;
    const arr = new Float64Array(N);
    let seed = 1337;
    for (let i = 0; i < N; i++) {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      arr[i] = Math.sin(seed * 1e-6) + Math.cos(i * 0.013);
    }
    arr.sort();
    let checksum = 0;
    for (let i = 0; i < N; i += 97) checksum += arr[i];
    const jsComputeMs = performance.now() - tJs0;

    // 2. 90-frame interactive Canvas 2D + DOM HUD update pacing
    const cv = document.getElementById('c');
    const ctx = cv.getContext('2d');
    const hud = document.getElementById('hud');
    const W = cv.width, H = cv.height;
    const P = 450;
    const px = new Float32Array(P), py = new Float32Array(P);
    const vx = new Float32Array(P), vy = new Float32Array(P);
    for (let i = 0; i < P; i++) {
      px[i] = (i * 73) % W;
      py[i] = (i * 137) % H;
      vx[i] = ((i % 7) - 3) * 1.4 + 0.5;
      vy[i] = ((i % 5) - 2) * 1.4 + 0.5;
    }

    const totalFrames = 90;
    const deltas = [];
    let lastTs = null;
    let frame = 0;
    const tAnim0 = performance.now();

    function step(ts) {
      if (lastTs !== null) deltas.push(ts - lastTs);
      lastTs = ts;
      ctx.fillStyle = 'rgba(14,16,21,0.30)';
      ctx.fillRect(0, 0, W, H);
      for (let i = 0; i < P; i++) {
        px[i] += vx[i]; py[i] += vy[i];
        if (px[i] < 0 || px[i] > W) vx[i] = -vx[i];
        if (py[i] < 0 || py[i] > H) vy[i] = -vy[i];
        ctx.fillStyle = `hsl(${(i * 3 + frame * 4) % 360}, 75%, 60%)`;
        ctx.fillRect(px[i], py[i], 5, 5);
      }
      // Draw connecting lines for first 80 particles
      ctx.strokeStyle = 'rgba(130,175,255,0.16)';
      ctx.beginPath();
      for (let i = 0; i < 80; i++) {
        ctx.moveTo(px[i], py[i]);
        ctx.lineTo(px[i + 1], py[i + 1]);
      }
      ctx.stroke();
      hud.textContent = `Frame ${frame + 1}/${totalFrames} · checksum=${checksum.toFixed(2)}`;
      frame++;
      if (frame < totalFrames) {
        requestAnimationFrame(step);
      } else {
        const animTotalMs = performance.now() - tAnim0;
        resolve({
          js_compute_ms: jsComputeMs,
          anim_total_ms: animTotalMs,
          frames: deltas.length,
          deltas_ms: deltas,
          checksum: checksum
        });
      }
    }
    requestAnimationFrame(step);
  });
};
</script></body></html>"""
    return html.encode("utf-8")


def make_table_html(page_idx: int) -> bytes:
    rows = []
    for i in range(1800):
        rows.append(
            f"<tr><td>{page_idx}-{i:04d}</td><td>service-worker-{i % 32}</td>"
            f"<td>{(i * 41) % 997} ms</td><td>{(i * 13) % 512} KiB</td><td>OK</td></tr>"
        )
    html = f"""<!doctype html><html><head><meta charset="utf-8"><title>Page {page_idx}</title>
<style>
  body {{ margin:0; background:#0e1015; color:#eef0f5; font-family:system-ui,sans-serif; padding:16px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12.5px; }}
  th, td {{ text-align:left; padding:5px 10px; border-bottom:1px solid rgba(255,255,255,.06); }}
  tr:nth-child(even) {{ background:rgba(255,255,255,.02); }}
</style></head><body>
<h2>Navigation Target #{page_idx}</h2>
<table><thead><tr><th>ID</th><th>Unit</th><th>Latency</th><th>RSS</th><th>State</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table>
</body></html>"""
    return html.encode("utf-8")


class BenchHTTPServer:
    def __init__(self):
        pages = {
            "/": b"<!doctype html><html><body><h1>Ferrite Bench Home</h1></body></html>",
            "/dom-heavy": make_dom_heavy_html(),
            "/interactive": make_interactive_raf_html(),
        }
        for i in range(1, 6):
            pages[f"/nav/{i}"] = make_table_html(i)
        self._pages = pages

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self_h):
                body = pages.get(self_h.path, b"Not Found")
                code = 200 if self_h.path in pages else 404
                self_h.send_response(code)
                self_h.send_header("Content-Type", "text/html; charset=utf-8")
                self_h.send_header("Content-Length", str(len(body)))
                self_h.send_header("Cache-Control", "no-store")
                self_h.end_headers()
                self_h.wfile.write(body)

            def log_message(self_h, fmt, *args):
                pass

        class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._srv = ThreadedTCPServer(("127.0.0.1", 0), Handler)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


# ---------------------------------------------------------------------------
# Stage 1: Helium Browser
# ---------------------------------------------------------------------------

def bench_helium(runs: int) -> dict[str, Any]:
    print(f"\n[Stage 1] Helium Browser (fresh profile + navigation + DOM/JS/Canvas rAF, {runs} runs)")
    srv = BenchHTTPServer()
    srv.start()
    base_url = f"http://127.0.0.1:{srv.port}"
    run_results = []

    try:
        for r in range(runs):
            profile_dir = Path(tempfile.mkdtemp(prefix="ferrite-helium-bench-"))
            cdp_port = 9240 + r
            log_file = profile_dir / "helium.log"
            cmd = [
                "/usr/bin/helium-browser",
                f"--user-data-dir={profile_dir}",
                f"--remote-debugging-port={cdp_port}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-sync",
                "--ozone-platform=wayland",
                "--window-size=1280,800",
                "about:blank",
            ]
            t_launch = time.perf_counter()
            with open(log_file, "wb") as lf:
                proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT)

            cdp_ready_ms = 0.0
            ws_page_url = None
            try:
                # Wait for CDP /json/list page target
                deadline = t_launch + 30.0
                while time.perf_counter() < deadline:
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.0) as resp:
                            targets = json.loads(resp.read().decode())
                        pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                        if pages:
                            cdp_ready_ms = (time.perf_counter() - t_launch) * 1000.0
                            ws_page_url = pages[0]["webSocketDebuggerUrl"]
                            break
                    except Exception:
                        time.sleep(0.025)
                if not ws_page_url:
                    raise RuntimeError(f"Helium CDP did not become ready. Log:\n{log_file.read_text(errors='replace')[-1000:]}")

                cdp = MiniCDP(ws_page_url, timeout=25.0)
                try:
                    cdp.call("Page.enable")
                    cdp.call("Performance.enable")
                    cdp.call("Runtime.enable")

                    def navigate_and_time(url: str, timeout: float = 20.0) -> dict[str, Any]:
                        cdp.drain_events()
                        t0 = time.perf_counter()
                        cdp.call("Page.navigate", {"url": url})
                        cdp.wait_event("Page.loadEventFired", timeout=timeout)
                        wall_ms = (time.perf_counter() - t0) * 1000.0
                        ev = cdp.call("Runtime.evaluate", {
                            "expression": """(() => {
                                const n = performance.getEntriesByType('navigation')[0];
                                return n ? {
                                    dom_interactive_ms: n.domInteractive,
                                    dcl_ms: n.domContentLoadedEventEnd,
                                    load_event_ms: n.loadEventEnd
                                } : {};
                            })()""",
                            "returnByValue": True,
                        })
                        perf_m = {m["name"]: m["value"] for m in cdp.call("Performance.getMetrics").get("metrics", [])}
                        nav = ev.get("result", {}).get("value", {}) or {}
                        return {
                            "wall_ms": round(wall_ms, 2),
                            "dom_interactive_ms": round(float(nav.get("dom_interactive_ms", 0.0)), 2),
                            "dcl_ms": round(float(nav.get("dcl_ms", 0.0)), 2),
                            "load_event_ms": round(float(nav.get("load_event_ms", 0.0)), 2),
                            "layout_s": round(float(perf_m.get("LayoutDuration", 0.0)), 4),
                            "recalc_style_s": round(float(perf_m.get("RecalcStyleDuration", 0.0)), 4),
                            "script_s": round(float(perf_m.get("ScriptDuration", 0.0)), 4),
                            "js_heap_mib": round(float(perf_m.get("JSHeapUsedSize", 0.0)) / (1024 * 1024), 2),
                        }

                    # 1) Heavy DOM + CSS Grid/Flex layout page
                    dom_res = navigate_and_time(f"{base_url}/dom-heavy")

                    # 2) Interactive JS compute + 90-frame Canvas 2D + DOM HUD rAF stress
                    _ = navigate_and_time(f"{base_url}/interactive")
                    raf_ev = cdp.call("Runtime.evaluate", {
                        "expression": "window.runInteractiveBench()",
                        "awaitPromise": True,
                        "returnByValue": True,
                    })
                    raf_val = raf_ev.get("result", {}).get("value", {}) or {}
                    deltas = [float(x) for x in raf_val.get("deltas_ms", [])]
                    anim_ms = float(raf_val.get("anim_total_ms", 0.0))
                    fps = (len(deltas) / (anim_ms / 1000.0)) if anim_ms > 0 else 0.0
                    interactive_res = {
                        "js_compute_ms": round(float(raf_val.get("js_compute_ms", 0.0)), 2),
                        "anim_total_ms": round(anim_ms, 2),
                        "fps": round(fps, 2),
                        "frame_mean_ms": round(statistics.mean(deltas), 2) if deltas else 0.0,
                        "frame_p95_ms": round(percentile(deltas, 95), 2) if deltas else 0.0,
                        "frame_p99_ms": round(percentile(deltas, 99), 2) if deltas else 0.0,
                        "frame_max_ms": round(max(deltas), 2) if deltas else 0.0,
                        "dropped_gt25ms": sum(1 for d in deltas if d > 25.0),
                    }

                    # 3) 5-page rapid local navigation chain
                    nav_times = []
                    t_chain0 = time.perf_counter()
                    for i in range(1, 6):
                        nav_times.append(navigate_and_time(f"{base_url}/nav/{i}")["wall_ms"])
                    nav_chain_ms = (time.perf_counter() - t_chain0) * 1000.0

                    # 4) Optional real-world network navigation (separate from deterministic local scores)
                    web_nav = {}
                    for label, wurl in [("example_com", "https://example.com/"), ("hn", "https://news.ycombinator.com/")]:
                        try:
                            web_nav[label] = navigate_and_time(wurl, timeout=12.0)["wall_ms"]
                        except Exception as e:
                            web_nav[label] = f"err:{type(e).__name__}"

                    # Sample browser process tree before shutdown
                    tree = collect_proc_tree(proc.pid)
                finally:
                    cdp.close()

                # Clean shutdown timing
                t_shut0 = time.perf_counter()
                proc.terminate()
                try:
                    proc.wait(timeout=8.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
                shutdown_ms = (time.perf_counter() - t_shut0) * 1000.0

                run_entry = {
                    "run": r + 1,
                    "cold_cdp_ready_ms": round(cdp_ready_ms, 2),
                    "dom_heavy": dom_res,
                    "interactive_raf": interactive_res,
                    "nav5_total_ms": round(nav_chain_ms, 2),
                    "nav5_avg_ms": round(statistics.mean(nav_times), 2),
                    "web_nav_ms": web_nav,
                    "proc_tree": tree,
                    "shutdown_ms": round(shutdown_ms, 2),
                }
                run_results.append(run_entry)
                print(
                    f"  run {r+1}: cold_start={run_entry['cold_cdp_ready_ms']:.0f}ms | "
                    f"dom_heavy={dom_res['wall_ms']:.0f}ms | "
                    f"js={interactive_res['js_compute_ms']:.0f}ms | "
                    f"rAF={interactive_res['fps']:.1f}fps (p95={interactive_res['frame_p95_ms']:.1f}ms) | "
                    f"5nav={nav_chain_ms:.0f}ms | rss={tree['rss_mib']:.0f}MiB"
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3.0)
                shutil.rmtree(profile_dir, ignore_errors=True)
    finally:
        srv.stop()

    def med(fn):
        return round(statistics.median([fn(x) for x in run_results]), 2)

    return {
        "runs": run_results,
        "summary": {
            "cold_cdp_ready_ms": med(lambda x: x["cold_cdp_ready_ms"]),
            "dom_heavy_wall_ms": med(lambda x: x["dom_heavy"]["wall_ms"]),
            "js_compute_ms": med(lambda x: x["interactive_raf"]["js_compute_ms"]),
            "raf_fps": med(lambda x: x["interactive_raf"]["fps"]),
            "raf_p95_ms": med(lambda x: x["interactive_raf"]["frame_p95_ms"]),
            "raf_p99_ms": med(lambda x: x["interactive_raf"]["frame_p99_ms"]),
            "nav5_total_ms": med(lambda x: x["nav5_total_ms"]),
            "rss_mib": med(lambda x: x["proc_tree"]["rss_mib"]),
            "shutdown_ms": med(lambda x: x["shutdown_ms"]),
        },
    }


# ---------------------------------------------------------------------------
# Stage 2: OBS Studio Launch + Steady-State Interactive Idle
# ---------------------------------------------------------------------------

def bench_obs(runs: int) -> dict[str, Any]:
    print(f"\n[Stage 2] OBS Studio (fresh profile launch milestones + 3s live idle + teardown, {runs} runs)")
    run_results = []
    for r in range(runs):
        cfg_root = Path(tempfile.mkdtemp(prefix="ferrite-obs-bench-"))
        obs_dir = cfg_root / "obs-studio"
        (obs_dir / "basic" / "profiles" / "Bench").mkdir(parents=True)
        (obs_dir / "basic" / "scenes").mkdir(parents=True)
        (obs_dir / "user.ini").write_text(
            "[General]\nFirstRun=true\nEnableAutoUpdates=false\nPreDistributionTestMode=false\nLastVersion=553648131\n"
        )
        (obs_dir / "global.ini").write_text(
            "[General]\nFirstRun=true\nLastVersion=553648131\n[Basic]\nProfile=Bench\nProfileDir=Bench\nSceneCollection=Bench\nSceneCollectionFile=Bench\n"
        )

        env = os.environ.copy()
        env["XDG_CONFIG_HOME"] = str(cfg_root)
        cmd = [
            "/usr/bin/obs",
            "--verbose",
            "--multi",
            "--disable-shutdown-check",
            "--disable-missing-files-check",
            "--only-bundled-plugins",
            "--profile", "Bench",
            "--collection", "Bench",
        ]

        milestones: dict[str, float] = {}
        startup_done = threading.Event()
        t0 = time.perf_counter()
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        def reader():
            assert proc.stdout is not None
            for raw in proc.stdout:
                now_ms = (time.perf_counter() - t0) * 1000.0
                line = raw.decode("utf-8", errors="replace").strip()
                if "Platform:" in line and "qt_platform_ms" not in milestones:
                    milestones["qt_platform_ms"] = round(now_ms, 2)
                elif "OpenGL loaded successfully" in line and "opengl_ready_ms" not in milestones:
                    milestones["opengl_ready_ms"] = round(now_ms, 2)
                elif "video settings reset:" in line and "video_init_ms" not in milestones:
                    milestones["video_init_ms"] = round(now_ms, 2)
                elif "Startup complete" in line and "startup_complete_ms" not in milestones:
                    milestones["startup_complete_ms"] = round(now_ms, 2)
                    startup_done.set()

        t_rd = threading.Thread(target=reader, daemon=True)
        t_rd.start()

        try:
            startup_done.wait(timeout=20.0)
            if "startup_complete_ms" not in milestones:
                # Fallback if OBS version formats final marker differently
                milestones["startup_complete_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

            # 3.0s steady-state interactive idle measurement + jitter probe
            probe = JitterProbe(0.010)
            probe.start()
            s0 = collect_proc_tree(proc.pid)
            t_idle0 = time.perf_counter()
            peak_rss = s0["rss_mib"]
            peak_threads = s0["threads"]
            while time.perf_counter() - t_idle0 < 3.0:
                time.sleep(0.25)
                cur = collect_proc_tree(proc.pid)
                peak_rss = max(peak_rss, cur["rss_mib"])
                peak_threads = max(peak_threads, cur["threads"])
            s1 = collect_proc_tree(proc.pid)
            idle_dt = time.perf_counter() - t_idle0
            jitter = probe.stop()

            cpu_delta_s = max(0.0, (s1["utime_s"] + s1["stime_s"]) - (s0["utime_s"] + s0["stime_s"]))
            idle_cpu_pct = (cpu_delta_s / idle_dt * 100.0) if idle_dt > 0 else 0.0
            ctx_per_s = ((s1["vol_ctx"] + s1["invol_ctx"]) - (s0["vol_ctx"] + s0["invol_ctx"])) / idle_dt

            t_shut0 = time.perf_counter()
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=8.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            shutdown_ms = (time.perf_counter() - t_shut0) * 1000.0
            t_rd.join(timeout=2.0)

            entry = {
                "run": r + 1,
                "milestones": milestones,
                "idle_cpu_pct": round(idle_cpu_pct, 2),
                "idle_ctx_per_s": round(ctx_per_s, 1),
                "peak_rss_mib": round(peak_rss, 2),
                "peak_threads": peak_threads,
                "jitter": jitter,
                "shutdown_ms": round(shutdown_ms, 2),
            }
            run_results.append(entry)
            print(
                f"  run {r+1}: startup={milestones.get('startup_complete_ms', 0):.0f}ms "
                f"(gl={milestones.get('opengl_ready_ms', 0):.0f}ms) | "
                f"idle_cpu={idle_cpu_pct:.1f}% | rss={peak_rss:.0f}MiB | "
                f"jitter_p99={jitter['p99_ms']:.2f}ms | shutdown={shutdown_ms:.0f}ms"
            )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
            shutil.rmtree(cfg_root, ignore_errors=True)

    def med(fn):
        return round(statistics.median([fn(x) for x in run_results]), 2)

    return {
        "runs": run_results,
        "summary": {
            "opengl_ready_ms": med(lambda x: x["milestones"].get("opengl_ready_ms", 0.0)),
            "startup_complete_ms": med(lambda x: x["milestones"].get("startup_complete_ms", 0.0)),
            "idle_cpu_pct": med(lambda x: x["idle_cpu_pct"]),
            "peak_rss_mib": med(lambda x: x["peak_rss_mib"]),
            "jitter_p99_ms": med(lambda x: x["jitter"]["p99_ms"]),
            "shutdown_ms": med(lambda x: x["shutdown_ms"]),
        },
    }


# ---------------------------------------------------------------------------
# Stage 3: CPU-Intensive Media Encode (ffmpeg 1080p60 x264 + Scheduler Jitter)
# ---------------------------------------------------------------------------

def bench_ffmpeg(runs: int) -> dict[str, Any]:
    frames = 360  # 6 seconds of 1080p60 video + audio
    print(f"\n[Stage 3] FFmpeg 1080p60 x264 All-Core Encode ({frames} frames, {runs} runs + scheduler jitter)")
    cmd = [
        "/usr/bin/ffmpeg",
        "-hide_banner", "-nostats", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=60:duration=6",
        "-f", "lavfi", "-i", "anoisesrc=d=6:c=pink:r=48000",
        "-c:v", "libx264", "-preset", "medium", "-crf", "22", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-f", "matroska", "/dev/null",
    ]
    run_results = []
    for r in range(runs):
        res = run_timed_cmd(cmd, probe_jitter=True)
        res.pop("_stderr", None)
        res.pop("_stdout", None)
        res["run"] = r + 1
        res["encode_fps"] = round(frames / res["wall_s"], 2)
        run_results.append(res)
        print(
            f"  run {r+1}: wall={res['wall_s']:.3f}s ({res['encode_fps']:.1f} fps) | "
            f"user={res['user_s']:.2f}s sys={res['sys_s']:.2f}s ({res['sys_pct']:.1f}%) | "
            f"par={res['parallelism']:.1f}x | jitter_p99={res['jitter']['p99_ms']:.2f}ms"
        )

    def med(fn):
        return round(statistics.median([fn(x) for x in run_results]), 3)

    return {
        "frames": frames,
        "runs": run_results,
        "summary": {
            "wall_s": med(lambda x: x["wall_s"]),
            "encode_fps": round(statistics.median([x["encode_fps"] for x in run_results]), 2),
            "user_s": med(lambda x: x["user_s"]),
            "sys_s": med(lambda x: x["sys_s"]),
            "sys_pct": round(statistics.median([x["sys_pct"] for x in run_results]), 2),
            "parallelism": round(statistics.median([x["parallelism"] for x in run_results]), 2),
            "jitter_p99_ms": med(lambda x: x["jitter"]["p99_ms"]),
            "jitter_max_ms": med(lambda x: x["jitter"]["max_ms"]),
        },
    }


# ---------------------------------------------------------------------------
# Stage 4: All-Core C Library Compilation (zstd 1.5.7 via gcc + make)
# ---------------------------------------------------------------------------

def bench_c_build(runs: int) -> dict[str, Any]:
    ncpu = os.cpu_count() or 1
    print(f"\n[Stage 4] C Library Compilation: zstd 1.5.7 (gcc + make -j{ncpu}, {runs} runs, + -j1 scaling)")
    if not ZSTD_TARBALL.exists():
        raise FileNotFoundError(f"Missing {ZSTD_TARBALL} — run cache setup first.")

    work = Path(tempfile.mkdtemp(prefix="ferrite-cbuild-bench-"))
    try:
        with tarfile.open(ZSTD_TARBALL, "r:gz") as tf:
            tf.extractall(work, filter="data")
        src_dir = work / "zstd-1.5.7"

        # 4a) Single-core libzstd build (-j1) to measure single-core compiler speed & scaling
        run_timed_cmd(["make", "-C", str(src_dir / "lib"), "clean"], probe_jitter=False)
        j1_res = run_timed_cmd(
            ["make", "-C", str(src_dir / "lib"), "-j1", "libzstd.a", "MOREFLAGS=-O2"],
            probe_jitter=False,
        )
        j1_res.pop("_stderr", None)
        j1_res.pop("_stdout", None)
        print(f"  libzstd -j1: wall={j1_res['wall_s']:.3f}s | user={j1_res['user_s']:.2f}s sys={j1_res['sys_s']:.2f}s")

        # 4b) All-core full zstd (lib + cli) clean builds
        all_runs = []
        for r in range(runs):
            run_timed_cmd(["make", "-C", str(src_dir), "clean"], probe_jitter=False)
            res = run_timed_cmd(
                ["make", "-C", str(src_dir), f"-j{ncpu}", "zstd", "lib-mt", "MOREFLAGS=-O2"],
                probe_jitter=True,
            )
            res.pop("_stderr", None)
            res.pop("_stdout", None)
            res["run"] = r + 1
            all_runs.append(res)
            print(
                f"  all-core run {r+1}: wall={res['wall_s']:.3f}s | "
                f"user={res['user_s']:.2f}s sys={res['sys_s']:.2f}s ({res['sys_pct']:.1f}%) | "
                f"par={res['parallelism']:.1f}x | jitter_p99={res['jitter']['p99_ms']:.2f}ms"
            )
    finally:
        shutil.rmtree(work, ignore_errors=True)

    def med(fn):
        return round(statistics.median([fn(x) for x in all_runs]), 3)

    return {
        "ncpu": ncpu,
        "lib_j1": j1_res,
        "runs": all_runs,
        "summary": {
            "lib_j1_wall_s": j1_res["wall_s"],
            "all_core_wall_s": med(lambda x: x["wall_s"]),
            "user_s": med(lambda x: x["user_s"]),
            "sys_s": med(lambda x: x["sys_s"]),
            "sys_pct": round(statistics.median([x["sys_pct"] for x in all_runs]), 2),
            "parallelism": round(statistics.median([x["parallelism"] for x in all_runs]), 2),
            "minflt": int(statistics.median([x["minflt"] for x in all_runs])),
            "jitter_p99_ms": med(lambda x: x["jitter"]["p99_ms"]),
            "jitter_max_ms": med(lambda x: x["jitter"]["max_ms"]),
        },
    }


# ---------------------------------------------------------------------------
# Stage 5: Rust Compilation (ferrite kernel itself, clean + incremental)
# ---------------------------------------------------------------------------

def bench_rust_build(runs: int) -> dict[str, Any]:
    ncpu = os.cpu_count() or 1
    print(f"\n[Stage 5] Rust Compilation: ferrite kernel (cargo build --release --offline, {runs} clean + 3 incr)")
    env = os.environ.copy()
    cargo_home_bin = str(Path.home() / ".cargo" / "bin")
    env["PATH"] = f"{cargo_home_bin}:{env.get('PATH', '')}"

    target_root = Path(tempfile.mkdtemp(prefix="ferrite-rustbuild-bench-"))
    clean_runs = []
    incr_runs = []
    try:
        for r in range(runs):
            tdir = target_root / f"run-{r}"
            env["CARGO_TARGET_DIR"] = str(tdir)
            res = run_timed_cmd(
                ["cargo", "build", "--release", "--offline"],
                cwd=REPO_ROOT,
                env=env,
                probe_jitter=True,
            )
            res.pop("_stderr", None)
            res.pop("_stdout", None)
            res["run"] = r + 1
            clean_runs.append(res)
            print(
                f"  clean run {r+1}: wall={res['wall_s']:.3f}s | "
                f"user={res['user_s']:.2f}s sys={res['sys_s']:.2f}s ({res['sys_pct']:.1f}%) | "
                f"par={res['parallelism']:.1f}x | jitter_p99={res['jitter']['p99_ms']:.2f}ms"
            )
            # Keep last run's target dir for incremental benchmark; remove earlier ones
            if r < runs - 1:
                shutil.rmtree(tdir, ignore_errors=True)

        # 5b) Incremental rebuild (touch kernel/src/main.rs, preserve original mtime after!)
        main_rs = REPO_ROOT / "kernel" / "src" / "main.rs"
        orig_st = main_rs.stat()
        env["CARGO_TARGET_DIR"] = str(target_root / f"run-{runs - 1}")
        try:
            for r in range(3):
                os.utime(main_rs, None)
                res = run_timed_cmd(
                    ["cargo", "build", "--release", "--offline"],
                    cwd=REPO_ROOT,
                    env=env,
                    probe_jitter=True,
                )
                res.pop("_stderr", None)
                res.pop("_stdout", None)
                res["run"] = r + 1
                incr_runs.append(res)
                print(
                    f"  incr  run {r+1}: wall={res['wall_s']:.3f}s | "
                    f"user={res['user_s']:.2f}s sys={res['sys_s']:.2f}s ({res['sys_pct']:.1f}%) | "
                    f"par={res['parallelism']:.1f}x"
                )
        finally:
            os.utime(main_rs, (orig_st.st_atime, orig_st.st_mtime))
    finally:
        shutil.rmtree(target_root, ignore_errors=True)

    def med(items, fn):
        return round(statistics.median([fn(x) for x in items]), 3)

    return {
        "ncpu": ncpu,
        "clean_runs": clean_runs,
        "incremental_runs": incr_runs,
        "summary": {
            "clean_wall_s": med(clean_runs, lambda x: x["wall_s"]),
            "clean_user_s": med(clean_runs, lambda x: x["user_s"]),
            "clean_sys_s": med(clean_runs, lambda x: x["sys_s"]),
            "clean_sys_pct": round(statistics.median([x["sys_pct"] for x in clean_runs]), 2),
            "clean_parallelism": round(statistics.median([x["parallelism"] for x in clean_runs]), 2),
            "clean_jitter_p99_ms": med(clean_runs, lambda x: x["jitter"]["p99_ms"]),
            "incr_wall_s": med(incr_runs, lambda x: x["wall_s"]),
            "incr_user_s": med(incr_runs, lambda x: x["user_s"]),
            "incr_sys_s": med(incr_runs, lambda x: x["sys_s"]),
        },
    }


# ---------------------------------------------------------------------------
# Report formatting & side-by-side Linux vs Ferrite comparator
# ---------------------------------------------------------------------------

def render_markdown(data: dict[str, Any]) -> str:
    si = data["system"]
    st = data["stages"]
    lines = [
        f"# Userland Benchmark Gauntlet — `{data['label']}`",
        "",
        f"- **OS / Kernel:** `{si['sysname']} {si['release']}`",
        f"- **CPU:** `{si['cpu_model']}` ({si['ncpu']} logical CPUs), **{si['mem_total_mb']} MiB RAM**",
        f"- **Session:** `{si['session_type']}` (`{si['wayland_display']}`)",
        f"- **Tooling:** `{si['gcc']}` · `{si['rustc']}` · `{si['helium']}` · `{si['obs']}`",
        f"- **Timestamp:** `{si['timestamp']}`",
        "",
        "## Summary Metrics",
        "",
        "| Stage | Metric | Value |",
        "| :--- | :--- | ---: |",
    ]
    if "helium" in st:
        s = st["helium"]["summary"]
        lines += [
            f"| **Helium** | Fresh-profile cold start -> CDP ready | **{s['cold_cdp_ready_ms']:.0f} ms** |",
            f"| **Helium** | Heavy DOM (3,500 cards) load | **{s['dom_heavy_wall_ms']:.0f} ms** |",
            f"| **Helium** | JS 250k Float64 compute | **{s['js_compute_ms']:.1f} ms** |",
            f"| **Helium** | Interactive 90-frame Canvas+DOM rAF | **{s['raf_fps']:.1f} FPS** (p95 {s['raf_p95_ms']:.1f} ms, p99 {s['raf_p99_ms']:.1f} ms) |",
            f"| **Helium** | 5-page rapid navigation chain | **{s['nav5_total_ms']:.0f} ms** |",
            f"| **Helium** | Process-tree RSS / Shutdown | {s['rss_mib']:.0f} MiB / {s['shutdown_ms']:.0f} ms |",
        ]
    if "obs" in st:
        s = st["obs"]["summary"]
        lines += [
            f"| **OBS Studio** | EGL/OpenGL init ready | **{s['opengl_ready_ms']:.0f} ms** |",
            f"| **OBS Studio** | Fresh-profile startup complete | **{s['startup_complete_ms']:.0f} ms** |",
            f"| **OBS Studio** | 3s live idle CPU / RSS | {s['idle_cpu_pct']:.1f}% / {s['peak_rss_mib']:.0f} MiB |",
            f"| **OBS Studio** | Idle 10ms wakeup jitter (p99) / Shutdown | {s['jitter_p99_ms']:.2f} ms / {s['shutdown_ms']:.0f} ms |",
        ]
    if "ffmpeg" in st:
        s = st["ffmpeg"]["summary"]
        lines += [
            f"| **FFmpeg x264** | 1080p60 360-frame encode wall time | **{s['wall_s']:.3f} s** ({s['encode_fps']:.1f} FPS) |",
            f"| **FFmpeg x264** | User / Sys CPU (parallelism) | {s['user_s']:.2f}s / {s['sys_s']:.2f}s ({s['sys_pct']:.1f}% sys, {s['parallelism']:.1f}x) |",
            f"| **FFmpeg x264** | Concurrent 10ms wakeup jitter (p99 / max) | **{s['jitter_p99_ms']:.2f} ms / {s['jitter_max_ms']:.2f} ms** |",
        ]
    if "c_build" in st:
        s = st["c_build"]["summary"]
        lines += [
            f"| **C Build (zstd)** | `libzstd` single-core (`-j1`) | **{s['lib_j1_wall_s']:.3f} s** |",
            f"| **C Build (zstd)** | All-core (`-j{st['c_build']['ncpu']}`) full clean build | **{s['all_core_wall_s']:.3f} s** |",
            f"| **C Build (zstd)** | User / Sys CPU (parallelism) | {s['user_s']:.2f}s / {s['sys_s']:.2f}s ({s['sys_pct']:.1f}% sys, {s['parallelism']:.1f}x) |",
            f"| **C Build (zstd)** | Concurrent 10ms wakeup jitter (p99 / max) | **{s['jitter_p99_ms']:.2f} ms / {s['jitter_max_ms']:.2f} ms** |",
        ]
    if "rust_build" in st:
        s = st["rust_build"]["summary"]
        lines += [
            f"| **Rust Build (ferrite)** | Clean `cargo build --release` | **{s['clean_wall_s']:.3f} s** |",
            f"| **Rust Build (ferrite)** | Clean User / Sys CPU (parallelism) | {s['clean_user_s']:.2f}s / {s['clean_sys_s']:.2f}s ({s['clean_sys_pct']:.1f}% sys, {s['clean_parallelism']:.1f}x) |",
            f"| **Rust Build (ferrite)** | Concurrent 10ms wakeup jitter (p99) | **{s['clean_jitter_p99_ms']:.2f} ms** |",
            f"| **Rust Build (ferrite)** | Incremental rebuild (`main.rs` touch) | **{s['incr_wall_s']:.3f} s** |",
        ]
    lines.append("")
    return "\n".join(lines)


def compare_reports(base_path: Path, cand_path: Path) -> str:
    b = json.loads(base_path.read_text())
    c = json.loads(cand_path.read_text())
    bs, cs = b["stages"], c["stages"]

    metrics = [
        ("helium", "cold_cdp_ready_ms", "Helium cold start (ms)", True),
        ("helium", "dom_heavy_wall_ms", "Helium heavy DOM load (ms)", True),
        ("helium", "js_compute_ms", "Helium JS compute (ms)", True),
        ("helium", "raf_fps", "Helium interactive rAF (FPS)", False),
        ("helium", "raf_p95_ms", "Helium rAF p95 frame (ms)", True),
        ("helium", "nav5_total_ms", "Helium 5-page nav (ms)", True),
        ("obs", "opengl_ready_ms", "OBS OpenGL init (ms)", True),
        ("obs", "startup_complete_ms", "OBS startup complete (ms)", True),
        ("obs", "idle_cpu_pct", "OBS idle CPU (%)", True),
        ("obs", "jitter_p99_ms", "OBS idle jitter p99 (ms)", True),
        ("ffmpeg", "wall_s", "FFmpeg 1080p60 x264 wall (s)", True),
        ("ffmpeg", "encode_fps", "FFmpeg encode throughput (FPS)", False),
        ("ffmpeg", "sys_pct", "FFmpeg sys CPU share (%)", True),
        ("ffmpeg", "jitter_p99_ms", "FFmpeg load jitter p99 (ms)", True),
        ("c_build", "lib_j1_wall_s", "C build zstd -j1 (s)", True),
        ("c_build", "all_core_wall_s", "C build zstd -jN wall (s)", True),
        ("c_build", "sys_pct", "C build sys CPU share (%)", True),
        ("c_build", "parallelism", "C build parallelism (x)", False),
        ("c_build", "jitter_p99_ms", "C build load jitter p99 (ms)", True),
        ("rust_build", "clean_wall_s", "Rust build ferrite clean (s)", True),
        ("rust_build", "clean_sys_pct", "Rust build sys CPU share (%)", True),
        ("rust_build", "clean_parallelism", "Rust build parallelism (x)", False),
        ("rust_build", "clean_jitter_p99_ms", "Rust build load jitter p99 (ms)", True),
        ("rust_build", "incr_wall_s", "Rust build incremental (s)", True),
    ]

    lines = [
        f"# Comparison: `{b['label']}` (baseline) vs `{c['label']}`",
        "",
        f"| Metric | {b['label']} | {c['label']} | Delta | Ratio |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for stage, key, label, lower_better in metrics:
        if stage not in bs or stage not in cs:
            continue
        bv = bs[stage]["summary"].get(key)
        cv = cs[stage]["summary"].get(key)
        if bv is None or cv is None:
            continue
        if bv == 0:
            ratio_s = "—"
            delta_s = f"{cv - bv:+.2f}"
        else:
            pct = (cv - bv) / bv * 100.0
            ratio = (bv / cv) if (lower_better and cv > 0) else (cv / bv)
            good = (cv <= bv) if lower_better else (cv >= bv)
            tag = "faster" if good else "slower"
            delta_s = f"{pct:+.1f}%"
            ratio_s = f"{ratio:.2f}x ({tag})"
        lines.append(f"| {label} | {bv:.2f} | {cv:.2f} | {delta_s} | {ratio_s} |")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Ferrite OS vs Linux Userland Benchmark Gauntlet")
    ap.add_argument("--label", help="Run label (default: auto from uname)")
    ap.add_argument("--stages", default="helium,obs,ffmpeg,c_build,rust_build", help="Comma-separated stages")
    ap.add_argument("--runs", type=int, default=3, help="Runs for compile/encode stages (browser/obs use max(2, runs-1))")
    ap.add_argument("--out", help="Output JSON path (default: results/<label>.json)")
    ap.add_argument("--compare", nargs=2, metavar=("BASE_JSON", "CAND_JSON"), help="Compare two JSON reports")
    args = ap.parse_args()

    if args.compare:
        print(compare_reports(Path(args.compare[0]), Path(args.compare[1])))
        return 0

    si = sys_info()
    if args.label:
        label = args.label
    else:
        rel = si["release"].lower()
        label = "ferrite-baremetal" if "ferrite" in rel else f"linux-{si['release']}"

    stages_req = [s.strip() for s in args.stages.split(",") if s.strip()]
    ui_runs = max(2, args.runs - 1)

    print(f"=== Ferrite Userland Benchmark Gauntlet: {label} ===")
    print(f"Host: {si['sysname']} {si['release']} | {si['cpu_model']} ({si['ncpu']} CPUs)")

    out_data: dict[str, Any] = {"label": label, "system": si, "stages": {}}
    if "helium" in stages_req:
        out_data["stages"]["helium"] = bench_helium(ui_runs)
    if "obs" in stages_req:
        out_data["stages"]["obs"] = bench_obs(ui_runs)
    if "ffmpeg" in stages_req:
        out_data["stages"]["ffmpeg"] = bench_ffmpeg(args.runs)
    if "c_build" in stages_req:
        out_data["stages"]["c_build"] = bench_c_build(args.runs)
    if "rust_build" in stages_req:
        out_data["stages"]["rust_build"] = bench_rust_build(max(2, args.runs - 1))

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_json = Path(args.out) if args.out else (RESULTS_DIR / f"{label}.json")
    out_md = out_json.with_suffix(".md")
    out_json.write_text(json.dumps(out_data, indent=2) + "\n")
    md = render_markdown(out_data)
    out_md.write_text(md)

    print("\n" + md)
    print(f"Saved JSON: {out_json}")
    print(f"Saved MD:   {out_md}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

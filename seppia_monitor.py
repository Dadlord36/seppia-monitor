#!/usr/bin/env python3
"""Seppia Monitor — real-time engine/model stats widget.

Stdlib-only. Backends:
  * Seppia HTTP  /health + /v1/models + /v1/stats (state, queue, live progress)
  * Seppia stderr log tail ([seppia:perf] lines: accept, prefill/decode, reuse, kv fmt)
  * Seppia stdout banner log (dense/expert formats, drafter, vision)
  * nvidia-smi persistent query (-l 1): util, VRAM, power, temp
  * Windows counters via ctypes: CPU %, RAM

Pushes JSON snapshots over SSE at ~4 Hz. Frontend is one embedded HTML file.

Usage:
  python seppia_monitor.py [--port 8390] [--host 127.0.0.1]
      [--api http://127.0.0.1:8003] [--err-log PATH] [--out-log PATH]

Log auto-discovery: newest *.err.log / *.log under the Seppa_improvements
diagnostics dir (override with flags when logs live elsewhere).
"""
import argparse
import ctypes
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- state

class Shared:
    def __init__(self):
        self.lock = threading.Lock()
        self.gpu = {}
        self.health = {}
        self.model_id = ""
        self.max_ctx = 0
        self.perf = {}
        self.banner = {}
        self.live = {}
        self.last = {}
        self.kv_used = 0
        self.samples = []
        self.live_sig = None
        self.progress_seen_at = 0.0
        self.run_since = None
        self.gen_token = 0

    def set(self, **kw):
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, v)
            self.gen_token += 1

    def snapshot(self):
        with self.lock:
            return {
                "gpu": dict(self.gpu),
                "health": dict(self.health),
                "model_id": self.model_id,
                "max_ctx": self.max_ctx,
                "perf": dict(self.perf),
                "banner": dict(self.banner),
                "live": dict(self.live),
                "last": dict(self.last),
                "kv_used": self.kv_used,
                "run_elapsed_s": (time.time() - self.run_since
                                  if self.run_since else None),
                "token": self.gen_token,
            }

    def record_progress(self, pg, lr):
        now = time.monotonic()
        phase = pg.get("phase", "idle") if pg else "idle"
        with self.lock:
            perf = dict(self.perf)
            if lr:
                self.last = lr
            if phase == "idle":
                self.samples = []
            else:
                sample = {"t": now, "phase": phase,
                          "prefill_done": int(pg.get("prefill_done_tokens", 0)),
                          "generated": int(pg.get("generated_tokens", 0))}
                if self.samples and self.samples[-1]["phase"] == phase:
                    key = "prefill_done" if phase == "prefill" else "generated"
                    if sample[key] < self.samples[-1][key]:
                        self.samples = []
                self.samples.append(sample)
                self.samples = [x for x in self.samples if now - x["t"] < 10.0]
            samples = list(self.samples)

        def win_rate(counter, phase_name, current):
            best = None
            for smp in samples:
                if smp["phase"] != phase_name or smp[counter] > current:
                    continue
                dt = now - smp["t"]
                if dt < 0.8:
                    continue
                if best is None or smp["t"] < best["t"]:
                    best = smp
            if best is None:
                return 0.0
            dt = now - best["t"]
            return (current - best[counter]) / dt if dt > 0 else 0.0

        prefill_rate = 0.0
        decode_rate = 0.0
        if phase == "prefill":
            prefill_rate = win_rate("prefill_done", "prefill",
                                    int(pg.get("prefill_done_tokens", 0))) \
                or pg.get("prefill_tok_s", 0.0)
            decode_rate = (lr or {}).get("decode_tok_s") or perf.get("decode_tok_s", 0.0)
        elif phase == "decode":
            prefill_rate = pg.get("prefill_tok_s", 0.0) \
                or (lr or {}).get("prefill_tok_s") or perf.get("prefill_tok_s", 0.0)
            decode_rate = win_rate("generated", "decode",
                                   int(pg.get("generated_tokens", 0))) \
                or pg.get("decode_tok_s", 0.0)
        else:
            prefill_rate = (lr or {}).get("prefill_tok_s") or perf.get("prefill_tok_s", 0.0)
            decode_rate = (lr or {}).get("decode_tok_s") or perf.get("decode_tok_s", 0.0)
        accept = (lr or {}).get("spec_tokens_per_round") or perf.get("accept", 0.0)
        live = {
            "phase": phase,
            "prompt_tokens": int(pg.get("prompt_tokens", 0)) if pg else 0,
            "reused_tokens": int(pg.get("reused_tokens", 0)) if pg else 0,
            "prefill_done": int(pg.get("prefill_done_tokens", 0)) if pg else 0,
            "prefill_total": int(pg.get("prefill_total_tokens", 0)) if pg else 0,
            "generated": int(pg.get("generated_tokens", 0)) if pg else 0,
            "ctx_used": int(pg.get("ctx_used_tokens", 0)) if pg else 0,
            "elapsed_s": pg.get("elapsed_s", 0.0) if pg else 0.0,
            "ttft_s": pg.get("ttft_s", 0.0) if pg else 0.0,
            "prefill_tok_s": prefill_rate,
            "decode_tok_s": decode_rate,
            "accept": accept,
            "reuse": (lr or {}).get("reuse") or perf.get("reuse", ""),
        }
        sig = (live["phase"], int(live["prefill_tok_s"]), int(live["decode_tok_s"]),
               live["generated"], live["prefill_done"], round(live["elapsed_s"], 1),
               live["ttft_s"])
        with self.lock:
            if sig == self.live_sig:
                return
            self.live_sig = sig
        self.set(live=live)

S = Shared()

# ---------------------------------------------------------------- nvidia-smi

def gpu_thread():
    cmd = ["nvidia-smi",
           "--query-gpu=name,memory.used,memory.total,utilization.gpu,power.draw,power.limit,temperature.gpu",
           "--format=csv,noheader,nounits", "-l", "1"]
    while True:
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 text=True, bufsize=1)
            for line in p.stdout:
                parts = [x.strip() for x in line.split(",")]
                if len(parts) < 7:
                    continue
                try:
                    name = parts[0]
                    mem_used, mem_tot = float(parts[1]), float(parts[2])
                    util = float(parts[3])
                    power = float(parts[4]) if parts[4] not in ("N/A", "") else 0.0
                    plim = float(parts[5]) if parts[5] not in ("N/A", "") else 0.0
                    temp = float(parts[6])
                except ValueError:
                    continue
                S.set(gpu={"name": name, "mem_used_mb": mem_used, "mem_total_mb": mem_tot,
                           "util": util, "power_w": power, "power_limit_w": plim,
                           "temp_c": temp})
        except Exception:
            pass
        time.sleep(2)

# ---------------------------------------------------------------- system (Windows)

class _MEMSTAT(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

_k32 = ctypes.windll.kernel32
_cpu_last = {"idle": 0, "kern": 0, "user": 0, "t": 0.0}

_cpu_name_cache = None

def _short_cpu_name():
    global _cpu_name_cache
    if _cpu_name_cache is not None:
        return _cpu_name_cache
    name = ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            name = winreg.QueryValueEx(k, "ProcessorNameString")[0] or ""
    except Exception:
        name = os.environ.get("PROCESSOR_IDENTIFIER", "CPU")
    # "AMD Ryzen 9 5900X 12-Core Processor" -> "Ryzen 9 5900X";
    # "Intel(R) Core(TM) i7-13700K" -> "Core i7-13700K"
    for junk in ("(R)", "(TM)", "AMD ", "Intel "):
        name = name.replace(junk, "")
    for junk in (" Processor", " 12-Core", " with Radeon Graphics"):
        if junk in name:
            name = name.split(junk)[0]
    # env fallback "AMD64 Family 25 Model 33 Stepping 2, AuthenticAMD" -> keep first chunk
    if "Family" in name:
        name = "CPU"
    _cpu_name_cache = name.strip() or "CPU"
    return _cpu_name_cache

def system_stats():
    out = {"cpu_name": _short_cpu_name(), "cpu_pct": 0.0,
           "ram_used_gb": 0.0, "ram_total_gb": 0.0}
    try:
        idle = ctypes.c_ulonglong(); kern = ctypes.c_ulonglong(); user = ctypes.c_ulonglong()
        if _k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
            now = time.time()
            dt = now - _cpu_last["t"]
            if dt > 0.2 and _cpu_last["t"] > 0:
                d_idle = idle.value - _cpu_last["idle"]
                d_kern = kern.value - _cpu_last["kern"]
                d_user = user.value - _cpu_last["user"]
                total = d_kern + d_user
                if total > 0:
                    out["cpu_pct"] = max(0.0, min(100.0, 100.0 * (total - d_idle) / total))
            _cpu_last.update(idle=idle.value, kern=kern.value, user=user.value, t=now)
        ms = _MEMSTAT()
        ms.dwLength = ctypes.sizeof(ms)
        if _k32.GlobalMemoryStatusEx(ctypes.byref(ms)):
            out["ram_total_gb"] = ms.ullTotalPhys / float(1 << 30)
            out["ram_used_gb"] = (ms.ullTotalPhys - ms.ullAvailPhys) / float(1 << 30)
    except Exception:
        pass
    return out

# ---------------------------------------------------------------- seppia HTTP

def http_get(url, timeout=2.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))

def _poll_stats(api):
    try:
        st = http_get(api + "/v1/stats")
    except Exception:
        return
    if "progress" in st:
        with S.lock:
            S.progress_seen_at = time.monotonic()
    lr = st.get("last_request") or {}
    pg = st.get("progress") or {}
    kv = st.get("kv") or {}
    with S.lock:
        if kv.get("used_tokens") is not None:
            S.kv_used = int(kv["used_tokens"])
        if kv.get("max_tokens"):
            S.max_ctx = int(kv["max_tokens"])
        if "has_vision" in st:
            S.banner["vision"] = "enabled" if st["has_vision"] else "disabled"
        if kv.get("format"):
            S.banner["kv_fmt"] = kv["format"]
    S.record_progress(pg if pg else None, lr if lr else None)

def engine_thread(api):
    tick = 0
    while True:
        tick += 1
        running = False
        try:
            h = http_get(api + "/health")
            was = S.health.get("running", False)
            running = bool(h.get("running"))
            if h != S.health:
                S.set(health=h)
            with S.lock:
                if running and not was:
                    S.run_since = time.time()
                elif not running:
                    S.run_since = None
            if not S.model_id:
                m = http_get(api + "/v1/models")
                first = (m.get("data") or [{}])[0]
                S.set(model_id=first.get("id", ""), max_ctx=int(first.get("max_model_len", 0)))
            if running or was or tick % 4 == 0:
                _poll_stats(api)
        except Exception:
            with S.lock:
                if S.health:
                    S.health = {}
                    S.run_since = None
        time.sleep(0.25 if running else 0.5)

# ---------------------------------------------------------------- log tailing

PERF_RE = re.compile(
    r"kv_format=(?P<kv>\S+) reuse=(?P<reuse>\S+) reused=(?P<reused>\d+) "
    r"prefilled=(?P<prefilled>\d+) generated=(?P<generated>\d+) accept=(?P<accept>[\d.]+)/rnd "
    r"prefill=(?P<prefill_s>[\d.]+)s decode=(?P<decode_s>[\d.]+)s")
CHAT_RE = re.compile(r"tok_s=([\d.]+)")
BANNER_RE = re.compile(r"model\s+(?P<model>\S+)\s*\|\s*dense=(?P<dense>\S+)\s+expert=(?P<expert>\S+)\s*\|\s*kv\s+(?P<kv>\S+)")
DRAFT_RE = re.compile(r"drafter\s+(?P<draft>.+?)\s*\||\s+")

def _ingest_perf_line(line):
    if "[seppia:perf]" not in line or "warn" in line:
        return
    m = PERF_RE.search(line)
    if not m:
        return
    d = m.groupdict()
    gen = int(d["generated"]); dec = float(d["decode_s"])
    pre = float(d["prefill_s"]); pre_tok = int(d["prefilled"])
    S.set(perf={
        "kv_fmt": d["kv"], "reuse": d["reuse"],
        "reused": int(d["reused"]), "prefilled": pre_tok,
        "generated": gen, "accept": float(d["accept"]),
        "prefill_tok_s": (pre_tok / pre if pre > 0 else 0.0),
        "decode_tok_s": (gen / dec if dec > 0 else 0.0),
        "ttft_s": pre,
        "ctx_used": int(d["reused"]) + pre_tok + gen,
    })

def _ingest_banner_line(line):
    m = BANNER_RE.search(line)
    if m:
        with S.lock:
            S.banner["dense"] = m.group("dense")
            S.banner["expert"] = m.group("expert")
    low = line.lower()
    if "vision" in low and ("enabled" in low or "loaded" in low):
        with S.lock:
            S.banner["vision"] = "enabled"

def newest(patterns):
    best = None
    for pat in patterns:
        for p in glob.glob(pat):
            if best is None or os.path.getmtime(p) > os.path.getmtime(best):
                best = p
    return best

def tail_thread(err_log, out_log):
    diag = r"F:\AI\Seppa_improvements"
    def opener(path):
        if path and os.path.exists(path) and time.time() - os.path.getmtime(path) < 600:
            f = open(path, "rb")
            f.seek(0, os.SEEK_END)
            return f
        return None
    err_f = opener(err_log)
    out_f = opener(out_log)
    while True:
        try:
            if err_f is None:
                err_f = opener(err_log or newest([os.path.join(diag, "*.err.log")]))
            if out_f is None:
                out_f = opener(out_log or newest([os.path.join(diag, "*.log")]))
            if err_f:
                data = err_f.read()
                if data:
                    for line in data.decode("utf-8", "replace").splitlines():
                        _ingest_perf_line(line)
            if out_f:
                data = out_f.read()
                if data:
                    for line in data.decode("utf-8", "replace").splitlines():
                        _ingest_banner_line(line)
        except Exception:
            pass
        time.sleep(0.5)

# ---------------------------------------------------------------- console attach (fallback perf source)

class _COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

class _SMALL_RECT(ctypes.Structure):
    _fields_ = [("Left", ctypes.c_short), ("Top", ctypes.c_short),
                ("Right", ctypes.c_short), ("Bottom", ctypes.c_short)]

class _CSBI(ctypes.Structure):
    _fields_ = [("dwSize", _COORD), ("dwCursorPosition", _COORD),
                ("wAttributes", ctypes.c_ushort), ("srWindow", _SMALL_RECT),
                ("dwMaximumWindowSize", _COORD)]

class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong),
                ("th32ProcessID", ctypes.c_ulong), ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", ctypes.c_ulong), ("cntThreads", ctypes.c_ulong),
                ("th32ParentProcessID", ctypes.c_ulong), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", ctypes.c_ulong), ("szExeFile", ctypes.c_wchar * 260)]

def _find_seppia_pid():
    snap = _k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return None
    try:
        me = _k32.GetCurrentProcessId()
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        if not _k32.Process32FirstW(snap, ctypes.byref(entry)):
            return None
        while True:
            if (entry.szExeFile.lower() == "seppia.exe"
                    and entry.th32ProcessID != me):
                return entry.th32ProcessID
            if not _k32.Process32NextW(snap, ctypes.byref(entry)):
                return None
    finally:
        _k32.CloseHandle(snap)

def console_thread():
    """Read perf/banner lines from the engine process's console buffer.

   _engines launched from a terminal print [seppia:perf] lines there; when no
    log file is redirected this is the only source. Requires the monitor to
    run console-less (pythonw) or in a process without its own console
    attachment conflicts — failures simply leave perf to the log tail.
    """
    attached_pid = None
    seen = set()
    while True:
        try:
            with S.lock:
                stats_fresh = time.monotonic() - S.progress_seen_at < 15.0
            if stats_fresh:
                time.sleep(2)
                continue
            pid = _find_seppia_pid()
            if pid is None:
                time.sleep(2)
                continue
            if pid != attached_pid:
                if attached_pid is not None:
                    _k32.FreeConsole()
                    attached_pid = None
                    seen.clear()
                if _k32.AttachConsole(pid):
                    attached_pid = pid
                else:
                    time.sleep(2)
                    continue
            h = _k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE of attached console
            if not h or h == ctypes.c_void_p(-1).value:
                time.sleep(1)
                continue
            info = _CSBI()
            if not _k32.GetConsoleScreenBufferInfo(h, ctypes.byref(info)):
                time.sleep(1)
                continue
            width = info.dwSize.X
            bottom = info.srWindow.Bottom
            rows = 160
            top = max(0, bottom - rows + 1)
            n = width * rows
            buf = (ctypes.c_wchar * n)()
            coord = _COORD(0, top)
            read = ctypes.c_ulong(0)
            if _k32.ReadConsoleOutputCharacterW(h, buf, n, coord, ctypes.byref(read)):
                text = ctypes.wstring_at(ctypes.addressof(buf), read.value)
                lines = text.split("\r\n")
                # only ingest lines not seen before (by content+approx position): track last perf line
                for line in lines:
                    key = line.strip()
                    if key and ("[seppia:perf]" in key or "model" in key and "dense=" in key):
                        if key not in seen:
                            seen.add(key)
                            _ingest_perf_line(key)
                            _ingest_banner_line(key)
                if len(seen) > 512:
                    seen = set(list(seen)[-128:])
        except Exception:
            pass
        time.sleep(1.0)

# ---------------------------------------------------------------- HTML

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Seppia Monitor</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; display:grid; place-items:center;
         background:#080809; font-family: ui-sans-serif, system-ui, "Segoe UI", Roboto, sans-serif;
         color:#e8e8e8; }
  .card { width:340px; padding:18px 20px 16px; background:#111113; border:1px solid #2a2a2e;
          border-radius:14px; box-shadow:0 18px 50px rgba(0,0,0,.55); }
  .head { display:flex; align-items:center; gap:8px; font-size:15px; font-weight:600; letter-spacing:.02em; }
  .dot { width:9px; height:9px; border-radius:50%; background:#5a5a60; flex:none; }
  .dot.run { background:#ff453a; box-shadow:0 0 8px #ff453a88; }
  .dot.idle { background:#30d158; }
  .head .right { margin-left:auto; color:#8a8a92; font-weight:400; font-size:13px;
                 font-variant-numeric: tabular-nums; }
  .lbl { margin-top:18px; font-size:11px; letter-spacing:.14em; color:#8a8a92; display:flex; }
  .lbl .right { margin-left:auto; letter-spacing:.02em; font-size:12px; }
  .speeds { display:flex; margin-top:6px; background:#17171a; border:1px solid #26262b;
            border-radius:10px; padding:10px 12px; }
  .cell { flex:1; min-width:0; }
  .cell + .cell { border-left:1px solid #222228; padding-left:12px; }
  .clab { font-size:11px; letter-spacing:.14em; color:#8a8a92; display:flex; align-items:center; gap:6px; }
  .clab::before { content:""; width:6px; height:6px; border-radius:50%; background:#3a3a40; flex:none; }
  #cell-prefill.active .clab::before { background:#ff9f0a; }
  #cell-decode.active .clab::before { background:#ff453a; }
  .cell.active .clab { color:#e8e8e8; }
  .cval { font-size:30px; font-weight:800; line-height:1.15; margin-top:2px;
          font-variant-numeric: tabular-nums; color:#5f5f68; white-space:nowrap; }
  .cell.active .cval { color:#e8e8e8; }
  .cval small { font-size:11px; font-weight:500; color:#8a8a92; }
  .csub { font-size:11.5px; color:#8a8a92; margin-top:2px; white-space:nowrap;
          overflow:hidden; text-overflow:ellipsis; }
  .bar.mini { height:4px; margin-top:6px; }
  .sub { margin-top:14px; font-size:12.5px; color:#8a8a92; font-variant-numeric: tabular-nums; }
  .sub b { color:#e8e8e8; font-weight:600; }
  .sec { margin-top:16px; font-size:12px; letter-spacing:.1em; color:#8a8a92; display:flex;
         border-top:1px solid #1c1c20; padding-top:12px; }
  .sec .right { margin-left:auto; letter-spacing:.02em; color:#c9c9cf; font-size:12.5px;
                font-variant-numeric: tabular-nums; }
  .row { display:flex; align-items:center; gap:10px; margin-top:7px; font-size:12.5px;
         font-variant-numeric: tabular-nums; }
  .row .name { width:56px; color:#a8a8b0; flex:none; }
  .row .val { margin-left:auto; color:#e8e8e8; flex:none; }
  .bar { flex:1; height:5px; border-radius:3px; background:#26262b; overflow:hidden; }
  .bar > i { display:block; height:100%; width:0%; background:#e8e8e8; border-radius:3px;
             transition:width .35s ease; }
  .bar.hot > i { background:#ff9f0a; }
  .bar.crit > i { background:#ff453a; }
  .engine { margin-top:16px; border:1px solid #3a3a40; border-radius:8px; padding:7px 10px;
            display:flex; gap:10px; font-size:12.5px; font-variant-numeric: tabular-nums; }
  .engine .tag { color:#8a8a92; flex:none; }
  .engine .val { margin-left:auto; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .kvrow { margin-top:12px; }
  .foot { margin-top:10px; }
  .foot .row .name { width:64px; }
</style></head>
<body>
<div class="card">
  <div class="head"><span class="dot" id="dot"></span><span id="state">offline</span>
    <span class="right" id="queue">– run · – wait</span></div>

  <div class="lbl">SPEED <span class="right" id="live-tag"></span></div>
  <div class="speeds">
    <div class="cell" id="cell-prefill">
      <div class="clab">PREFILL</div>
      <div class="cval"><span id="v-prefill-speed">—</span> <small>tok/s</small></div>
      <div class="csub" id="v-prefill-sub">–</div>
      <div class="bar mini" id="bar-prefill"><i></i></div>
    </div>
    <div class="cell" id="cell-decode">
      <div class="clab">DECODE</div>
      <div class="cval"><span id="v-decode-speed">—</span> <small>tok/s</small></div>
      <div class="csub" id="v-decode-sub">–</div>
    </div>
  </div>
  <div class="sub" id="subline">tokens <b>–</b> · ttft <b>–</b> elapsed <b>–</b></div>

  <div class="sec">GPU <span class="right" id="gpu-name">–</span></div>
  <div class="row"><span class="name">util</span><div class="bar" id="bar-util"><i></i></div><span class="val" id="v-util">–</span></div>
  <div class="row"><span class="name">vram</span><div class="bar" id="bar-vram"><i></i></div><span class="val" id="v-vram">–</span></div>
  <div class="row"><span class="name">power</span><div class="bar" id="bar-power"><i></i></div><span class="val" id="v-power">–</span></div>
  <div class="row"><span class="name">temp</span><div class="bar" id="bar-temp"><i></i></div><span class="val" id="v-temp">–</span></div>

  <div class="sec">SYSTEM <span class="right" id="cpu-name">–</span></div>
  <div class="row"><span class="name">cpu</span><div class="bar" id="bar-cpu"><i></i></div><span class="val" id="v-cpu">–</span></div>
  <div class="row"><span class="name">ram</span><div class="bar" id="bar-ram"><i></i></div><span class="val" id="v-ram">–</span></div>

  <div class="sec" style="margin-top:14px">KV <span class="right" id="v-kv">–</span></div>
  <div class="row kvrow"><div class="bar" id="bar-kv" style="flex:1"><i></i></div></div>

  <div class="engine"><span class="tag">engine</span><span class="val" id="v-engine">—</span></div>
  <div class="foot">
    <div class="row"><span class="name">kv fmt</span><span class="val" id="v-kvfmt">–</span></div>
    <div class="row"><span class="name">spec</span><span class="val" id="v-spec">–</span></div>
    <div class="row"><span class="name">reuse</span><span class="val" id="v-reuse">–</span></div>
    <div class="row"><span class="name">vision</span><span class="val" id="v-vision">–</span></div>
  </div>
</div>
<script>
const $ = id => document.getElementById(id);
const fmtInt = n => Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
function fmtTok(n) {
  if (!n && n !== 0) return "–";
  if (n >= 1e6) return (n/1e6).toFixed(n >= 1e7 ? 0 : 1).replace(/\.0$/,"") + "M";
  if (n >= 1e3) return Math.round(n/1e3) + "k";
  return "" + Math.round(n);
}
function bar(id, pct, hotAt, critAt) {
  const el = $(id), fill = el.firstElementChild;
  fill.style.width = Math.max(0, Math.min(100, pct)) + "%";
  el.classList.toggle("hot", pct >= hotAt && pct < critAt);
  el.classList.toggle("crit", pct >= critAt);
}
function render(s) {
  const h = s.health || {}, p = s.perf || {}, g = s.gpu || {}, b = s.banner || {};
  const live = s.live || {}, last = s.last || {};
  const phase = live.phase || "idle", isLive = phase === "prefill" || phase === "decode";
  const running = !!h.running, online = Object.keys(h).length > 0;
  $("dot").className = "dot" + (running ? " run" : online ? " idle" : "");
  $("state").textContent = phase === "prefill" ? "prefilling"
    : (running || phase === "decode") ? "generating" : online ? "idle" : "offline";
  $("queue").textContent = (h.waiting !== undefined) ? `1 run · ${h.waiting} wait` : "– run · – wait";
  $("live-tag").textContent = isLive ? "live" : "last turn";
  $("cell-prefill").classList.toggle("active", phase === "prefill");
  $("cell-decode").classList.toggle("active", phase === "decode");
  const preRate = live.prefill_tok_s || last.prefill_tok_s || p.prefill_tok_s || 0;
  const decRate = live.decode_tok_s || last.decode_tok_s || p.decode_tok_s || 0;
  const generated = live.generated || last.generated_tokens || p.generated || 0;
  const reused = live.reused_tokens || last.reused_tokens || p.reused || 0;
  const accept = live.accept || p.accept || 0;
  $("v-prefill-speed").textContent = preRate ? fmtInt(preRate) : "—";
  $("v-decode-speed").textContent = decRate ? decRate.toFixed(1) : "—";
  $("v-prefill-sub").textContent = live.prefill_total
    ? `${fmtInt(live.prefill_done)} / ${fmtInt(live.prefill_total)} tok`
    : reused ? `reused ${fmtTok(reused)}` : "–";
  $("v-decode-sub").textContent = `${fmtInt(generated)} tok` + (accept ? ` · accept ${accept.toFixed(1)}×` : "");
  if (live.prefill_total) bar("bar-prefill", 100 * live.prefill_done / live.prefill_total, 101, 102);
  const ttft = live.ttft_s || last.ttft_s || p.ttft_s;
  const el = isLive ? live.elapsed_s : s.run_elapsed_s;
  const tokPart = phase === "prefill"
    ? `prefilling <b>${fmtInt(live.prefill_done)}</b>`
    : `tokens <b>${generated ? fmtInt(generated) : "–"}</b>`;
  $("subline").innerHTML = tokPart +
    ` · ttft <b>${ttft ? ttft.toFixed(2) + "s" : "–"}</b> elapsed <b>${el ? el.toFixed(1) + "s" : "–"}</b>`;
  if (g.name) {
    $("gpu-name").textContent = `${g.name} ${Math.round(g.mem_total_mb/1024)}GB`;
    bar("bar-util", g.util, 85, 98); $("v-util").textContent = Math.round(g.util) + "%";
    const vp = 100 * g.mem_used_mb / g.mem_total_mb;
    bar("bar-vram", vp, 85, 96);
    $("v-vram").textContent = `${(g.mem_used_mb/1024).toFixed(1)}/${Math.round(g.mem_total_mb/1024)} GB`;
    const pp = g.power_limit_w > 0 ? 100 * g.power_w / g.power_limit_w : 0;
    bar("bar-power", pp, 80, 95);
    $("v-power").textContent = `${Math.round(g.power_w)}/${Math.round(g.power_limit_w)} W`;
    bar("bar-temp", 100 * g.temp_c / 95, 80, 92);
    $("v-temp").textContent = Math.round(g.temp_c) + "°C";
  }
  if (s.sys) {
    $("cpu-name").textContent = s.sys.cpu_name;
    bar("bar-cpu", s.sys.cpu_pct, 80, 95); $("v-cpu").textContent = Math.round(s.sys.cpu_pct) + "%";
    const rp = s.sys.ram_total_gb > 0 ? 100 * s.sys.ram_used_gb / s.sys.ram_total_gb : 0;
    bar("bar-ram", rp, 80, 95);
    $("v-ram").textContent = `${s.sys.ram_used_gb.toFixed(1)}/${Math.round(s.sys.ram_total_gb)} GB`;
  }
  const ctxUsed = (isLive ? live.ctx_used : 0) || s.kv_used || p.ctx_used || 0;
  if (s.max_ctx && ctxUsed) {
    bar("bar-kv", 100 * ctxUsed / s.max_ctx, 85, 97);
    $("v-kv").textContent = `${fmtTok(ctxUsed)} / ${fmtTok(s.max_ctx)}`;
  }
  const eng = [];
  if (b.dense) eng.push("dense=" + b.dense);
  if (b.expert) eng.push("expert=" + b.expert);
  $("v-engine").textContent = eng.join(" ") || (s.model_id || "—");
  $("v-kvfmt").textContent = b.kv_fmt || p.kv_fmt || "–";
  $("v-spec").textContent = accept ? `spec · ${accept.toFixed(2)}/rnd`
    : (live.phase || last.prompt_tokens || p.kv_fmt) ? "none" : "–";
  const reuseMode = live.reuse || last.reuse || p.reuse || "";
  $("v-reuse").textContent = reuseMode ? (reuseMode === "none" ? "none"
    : `${reuseMode} (${fmtTok(reused)})`) : "–";
  $("v-vision").textContent = b.vision || "–";
}
const es = new EventSource("/events");
es.onmessage = ev => { try { render(JSON.parse(ev.data)); } catch(e) {} };
es.onerror = () => { $("state").textContent = "reconnecting…"; };
</script>
</body></html>
"""

# ---------------------------------------------------------------- HTTP server

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            last = -1
            try:
                while True:
                    snap = S.snapshot()
                    snap["sys"] = system_stats()
                    if snap["token"] != last or True:
                        last = snap["token"]
                        data = json.dumps(snap, separators=(",", ":"))
                        self.wfile.write(f"data: {data}\n\n".encode())
                        self.wfile.flush()
                    time.sleep(0.25)
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif self.path == "/api/state":
            snap = S.snapshot()
            snap["sys"] = system_stats()
            body = json.dumps(snap).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

def main():
    ap = argparse.ArgumentParser(description="Seppia Monitor widget")
    ap.add_argument("--port", type=int, default=8390)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--api", default="http://127.0.0.1:8003")
    ap.add_argument("--err-log", default="")
    ap.add_argument("--out-log", default="")
    args = ap.parse_args()

    diag = r"F:\AI\Seppa_improvements"
    err_log = args.err_log or newest([os.path.join(diag, "*.err.log")])
    out_log = args.out_log or newest([os.path.join(diag, "*.log")])
    print(f"seppia-monitor: api={args.api} err_log={err_log} out_log={out_log}", flush=True)

    threading.Thread(target=gpu_thread, daemon=True).start()
    threading.Thread(target=engine_thread, args=(args.api,), daemon=True).start()
    threading.Thread(target=tail_thread, args=(err_log, out_log), daemon=True).start()
    threading.Thread(target=console_thread, daemon=True).start()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"seppia-monitor: http://{args.host}:{args.port}/", flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()

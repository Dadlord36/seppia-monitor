#!/usr/bin/env python3
"""Seppia Monitor — native desktop widget (Tkinter, no browser).

Reuses seppia_monitor's data sources (Seppia /health + log tail, persistent
nvidia-smi stream, Windows counters) and draws the stats card on a
borderless always-on-top window. Drag to move, right-click for menu.

Usage:
  python widget_tk.py [--api http://127.0.0.1:8003] [--err-log PATH] [--out-log PATH]
"""
import argparse
import os
import threading
import time
import tkinter as tk
from tkinter import font as tkfont

import seppia_monitor as sm

BG = "#111113"
DIM = "#8a8a92"
TEXT = "#e8e8e8"
TRACK = "#26262b"
HOT = "#ff9f0a"
CRIT = "#ff453a"
RUN = "#ff453a"
IDLE = "#30d158"
W, H = 340, 520


def fmt_int(n):
    return f"{int(round(n)):,}"


def fmt_tok(n):
    if n is None:
        return "–"
    if n >= 1e6:
        v = n / 1e6
        s = f"{v:.1f}".rstrip("0").rstrip(".")
        return s + "M"
    if n >= 1e3:
        return f"{round(n / 1e3)}k"
    return str(round(n))


class Widget:
    def __init__(self, root):
        self.f10 = tkfont.Font(family="Segoe UI", size=10)
        self.f9 = tkfont.Font(family="Segoe UI", size=9)
        self.f12b = tkfont.Font(family="Segoe UI", size=12, weight="bold")
        self.f42b = tkfont.Font(family="Segoe UI", size=42, weight="bold")
        self.root = root
        root.title("Seppia Monitor")
        root.configure(bg=BG)
        root.attributes("-topmost", True)
        root.overrideredirect(True)
        self.cv = tk.Canvas(root, width=W, height=H, bg=BG, highlightthickness=0)
        self.cv.pack()
        self._drag = None
        self.cv.bind("<ButtonPress-1>", self._press)
        self.cv.bind("<B1-Motion>", self._motion)
        self.cv.bind("<ButtonPress-3>", self._menu)
        root.bind("<Escape>", lambda _e: root.destroy())
        self.menu = tk.Menu(root, tearoff=0)
        self.menu.add_command(label="Always on top", command=self._toggle_top)
        self.menu.add_separator()
        self.menu.add_command(label="Exit", command=root.destroy)
        self.topmost = True
        self.tick()

    def _press(self, e):
        self._drag = (e.x_root, e.y_root, self.root.winfo_x(), self.root.winfo_y())

    def _motion(self, e):
        if self._drag:
            dx = e.x_root - self._drag[0]
            dy = e.y_root - self._drag[1]
            self.root.geometry(f"+{self._drag[2] + dx}+{self._drag[3] + dy}")

    def _menu(self, e):
        self.menu.post(e.x_root, e.y_root)

    def _toggle_top(self):
        self.topmost = not self.topmost
        self.root.attributes("-topmost", self.topmost)

    # -- drawing helpers -------------------------------------------------
    def _bar(self, x, y, w, pct, hot=85, crit=96):
        self.cv.create_rectangle(x, y, x + w, y + 5, fill=TRACK, outline="")
        color = CRIT if pct >= crit else HOT if pct >= hot else TEXT
        fw = max(0.0, min(100.0, pct)) / 100.0 * w
        if fw > 0:
            self.cv.create_rectangle(x, y, x + fw, y + 5, fill=color, outline="")

    def _fit(self, text, font, max_w):
        if font.measure(text) <= max_w:
            return text
        while text and font.measure(text + "…") > max_w:
            text = text[:-1]
        return text + "…"

    def _row(self, y, name, pct, value, hot=85, crit=96, bar_x=80):
        self.cv.create_text(20, y, anchor="w", text=name, fill="#a8a8b0", font=self.f10)
        vw = self.f10.measure(value)
        bar_w = max(40, W - 20 - vw - 10 - bar_x)
        self._bar(bar_x, y - 3, bar_w, pct, hot, crit)
        self.cv.create_text(W - 20, y, anchor="e", text=value, fill=TEXT, font=self.f10)

    def _kvrow(self, y, name, value):
        self.cv.create_text(20, y, anchor="w", text=name, fill="#a8a8b0",
                            font=("Segoe UI", 10))
        self.cv.create_text(W - 20, y, anchor="e", text=value, fill=TEXT,
                            font=("Segoe UI", 10))

    def draw(self, s):
        cv = self.cv
        cv.delete("all")
        h, p, g, b = s["health"], s["perf"], s["gpu"], s["banner"]
        running = bool(h.get("running"))
        online = bool(h)
        dot_color = RUN if running else IDLE if online else "#5a5a60"
        cv.create_oval(20, 16, 29, 25, fill=dot_color, outline="")
        state = "generating" if running else "idle" if online else "offline"
        cv.create_text(36, 20, anchor="w", text=state, fill=TEXT, font=("Segoe UI", 12, "bold"))
        q = f"1 run · {h.get('waiting', '–')} wait" if online else "– run · – wait"
        cv.create_text(W - 20, 20, anchor="e", text=q, fill=DIM, font=("Segoe UI", 10))

        cv.create_text(20, 58, anchor="w", text="DECODE SPEED", fill=DIM, font=("Segoe UI", 9))
        accept = p.get("accept", 0)
        cv.create_text(W - 20, 58, anchor="e",
                       text=f"accept {accept:.1f}×" if accept else "",
                       fill=DIM, font=("Segoe UI", 10))
        spd = p.get("decode_tok_s", 0)
        speed_txt = f"{spd:.1f}" if spd else "—"
        cv.create_text(20, 86, anchor="nw", text=speed_txt,
                       fill=TEXT if spd else DIM, font=self.f42b)
        cv.create_text(20 + self.f42b.measure(speed_txt) + 8, 108, anchor="w",
                       text="tok/s", fill=DIM, font=("Segoe UI", 13))

        el = s.get("run_elapsed_s")
        gen = p.get("generated")
        ttft = p.get("ttft_s")
        sub = (f"tokens {fmt_int(gen) if gen is not None else '–'} · "
               f"ttft {ttft:.2f}s · elapsed {el:.1f}s" if ttft is not None and el else
               f"tokens {fmt_int(gen) if gen is not None else '–'} · ttft – · elapsed –")
        cv.create_text(20, 140, anchor="w", text=self._fit(sub, self.f9, W - 40),
                       fill=DIM, font=self.f9)

        # GPU
        gname = f"{g.get('name','–')} {round(g.get('mem_total_mb',0)/1024)}GB" if g else "–"
        cv.create_text(20, 172, anchor="w", text="GPU", fill=DIM, font=("Segoe UI", 10))
        cv.create_text(W - 20, 172, anchor="e",
                       text=self._fit(gname, self.f10, W - 100),
                       fill="#c9c9cf", font=self.f10)
        if g:
            self._row(192, "util", g["util"], f"{round(g['util'])}%")
            vp = 100 * g["mem_used_mb"] / max(g["mem_total_mb"], 1)
            self._row(210, "vram", vp, f"{g['mem_used_mb']/1024:.1f}/{round(g['mem_total_mb']/1024)} GB")
            pp = 100 * g["power_w"] / g["power_limit_w"] if g["power_limit_w"] else 0
            self._row(228, "power", pp, f"{round(g['power_w'])}/{round(g['power_limit_w'])} W", 80, 95)
            self._row(246, "temp", 100 * g["temp_c"] / 95, f"{round(g['temp_c'])}°C", 80, 92)
        # SYSTEM
        sysd = s.get("sys") or {}
        cv.create_text(20, 278, anchor="w", text="SYSTEM", fill=DIM, font=("Segoe UI", 10))
        cv.create_text(W - 20, 278, anchor="e",
                       text=self._fit(sysd.get("cpu_name", "–"), self.f10, W - 110),
                       fill="#c9c9cf", font=self.f10)
        if sysd:
            self._row(298, "cpu", sysd["cpu_pct"], f"{round(sysd['cpu_pct'])}%")
            rp = 100 * sysd["ram_used_gb"] / sysd["ram_total_gb"] if sysd["ram_total_gb"] else 0
            self._row(316, "ram", rp, f"{sysd['ram_used_gb']:.1f}/{round(sysd['ram_total_gb'])} GB")
        # KV
        cv.create_text(20, 348, anchor="w", text="KV", fill=DIM, font=("Segoe UI", 10))
        if s.get("max_ctx") and p.get("ctx_used") is not None:
            cv.create_text(W - 20, 348, anchor="e",
                           text=f"{fmt_tok(p['ctx_used'])} / {fmt_tok(s['max_ctx'])}",
                           fill="#c9c9cf", font=("Segoe UI", 10))
            self._bar(20, 362, W - 40, 100 * p["ctx_used"] / s["max_ctx"], 85, 97)
        # engine box
        eng = " ".join(x for x in [f"dense={b['dense']}" if b.get("dense") else "",
                                   f"expert={b['expert']}" if b.get("expert") else ""] if x) \
            or s.get("model_id") or "—"
        cv.create_rectangle(20, 382, W - 20, 408, outline="#3a3a40", fill="")
        cv.create_text(28, 395, anchor="w", text="engine", fill=DIM, font=("Segoe UI", 10))
        cv.create_text(W - 28, 395, anchor="e", text=self._fit(eng, self.f10, W - 130),
                       fill=TEXT, font=self.f10)
        # foot rows
        self._kvrow(424, "kv fmt", p.get("kv_fmt") or "–")
        self._kvrow(442, "prefill", f"{round(p['prefill_tok_s'])} tok/s" if p.get("prefill_tok_s") else "–")
        spec = f"spec · {p['accept']:.2f}/rnd" if p.get("accept") else "none" if p else "–"
        self._kvrow(460, "spec", spec)
        reuse = "–"
        if p.get("reuse"):
            reuse = "none" if p["reuse"] == "none" else f"{p['reuse']} ({fmt_tok(p.get('reused', 0))})"
        self._kvrow(478, "reuse", reuse)
        self._kvrow(496, "vision", b.get("vision") or "–")

    def tick(self):
        snap = sm.S.snapshot()
        snap["sys"] = sm.system_stats()
        sig = (snap["token"], int(snap.get("run_elapsed_s") or 0),
               round(snap["sys"]["cpu_pct"]), round(snap["sys"]["ram_used_gb"] * 10))
        if sig != getattr(self, "_last_sig", None):
            self._last_sig = sig
            try:
                self.draw(snap)
            except Exception:
                pass
        self.root.after(250, self.tick)


def main():
    ap = argparse.ArgumentParser(description="Seppia Monitor desktop widget")
    ap.add_argument("--api", default="http://127.0.0.1:8003")
    ap.add_argument("--err-log", default="")
    ap.add_argument("--out-log", default="")
    args = ap.parse_args()

    diag = r"F:\AI\Seppa_improvements"
    err_log = args.err_log or sm.newest([os.path.join(diag, "*.err.log")])
    out_log = args.out_log or sm.newest([os.path.join(diag, "*.log")])

    threading.Thread(target=sm.gpu_thread, daemon=True).start()
    threading.Thread(target=sm.engine_thread, args=(args.api,), daemon=True).start()
    threading.Thread(target=sm.tail_thread, args=(err_log, out_log), daemon=True).start()
    threading.Thread(target=sm.console_thread, daemon=True).start()

    root = tk.Tk()
    Widget(root)
    # place near top-right of the primary screen
    sw = root.winfo_screenwidth()
    root.geometry(f"+{sw - W - 24}+24")
    root.mainloop()


if __name__ == "__main__":
    main()

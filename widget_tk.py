#!/usr/bin/env python3
"""Seppia Monitor — native desktop widget (Tkinter, no browser).

Reuses seppia_monitor's data sources (Seppia /health + /v1/stats live
progress, persistent nvidia-smi stream, Windows counters) and draws the
stats card on a borderless always-on-top window. Drag to move,
right-click for menu.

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
FAINT = "#5f5f68"
TEXT = "#e8e8e8"
TRACK = "#26262b"
HOT = "#ff9f0a"
CRIT = "#ff453a"
RUN = "#ff453a"
IDLE = "#30d158"
W, H = 340, 528
CELL_SPLIT = 170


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


def fmt_speed(v, decimals):
    if not v:
        return "—"
    if decimals == 0:
        return fmt_int(v)
    return f"{v:.1f}"


class Widget:
    def __init__(self, root):
        self.f9 = tkfont.Font(family="Segoe UI", size=9)
        self.f10 = tkfont.Font(family="Segoe UI", size=10)
        self.f12b = tkfont.Font(family="Segoe UI", size=12, weight="bold")
        self.f30b = tkfont.Font(family="Segoe UI", size=30, weight="bold")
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
    def _rrect(self, x0, y0, x1, y1, r, fill="", outline=""):
        pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
               x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
        return self.cv.create_polygon(pts, fill=fill, outline=outline, smooth=True)

    def _bar(self, x, y, w, pct, hot=85, crit=96, fill_color=None):
        self._rrect(x, y, x + w, y + 5, 2, fill=TRACK)
        color = fill_color or (CRIT if pct >= crit else HOT if pct >= hot else TEXT)
        fw = max(0.0, min(100.0, pct)) / 100.0 * w
        if fw > 2:
            self._rrect(x, y, x + fw, y + 5, 2, fill=color)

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
        self.cv.create_text(20, y, anchor="w", text=name, fill="#a8a8b0", font=self.f10)
        self.cv.create_text(W - 20, y, anchor="e", text=value, fill=TEXT, font=self.f10)

    def _speed_cell(self, x, label, value_txt, sub_txt, active, label_y, value_top, sub_y,
                    dot_color="#3a3a40"):
        label_color = TEXT if active else DIM
        value_color = TEXT if active else FAINT
        self.cv.create_oval(x, label_y - 3, x + 6, label_y + 3, fill=dot_color, outline="")
        self.cv.create_text(x + 12, label_y, anchor="w", text=label,
                            fill=label_color, font=self.f9)
        self.cv.create_text(x, value_top, anchor="nw", text=value_txt,
                            fill=value_color, font=self.f30b)
        unit_y = value_top + self.f30b.metrics("linespace") - self.f9.metrics("linespace")
        self.cv.create_text(x + self.f30b.measure(value_txt) + 6, unit_y, anchor="w",
                            text="tok/s", fill=DIM if active else FAINT, font=self.f9)
        sub = self._fit(sub_txt, self.f9, CELL_SPLIT - 32)
        self.cv.create_text(x, sub_y, anchor="w", text=sub, fill=DIM, font=self.f9)

    def draw(self, s):
        cv = self.cv
        cv.delete("all")
        h, p, g, b = s["health"], s["perf"], s["gpu"], s["banner"]
        live, last = s.get("live") or {}, s.get("last") or {}
        running = bool(h.get("running"))
        online = bool(h)
        phase = live.get("phase", "idle")
        dot_color = RUN if running else IDLE if online else "#5a5a60"
        cv.create_oval(20, 16, 29, 25, fill=dot_color, outline="")
        if phase == "prefill":
            state = "prefilling"
        elif running or phase == "decode":
            state = "generating"
        elif online:
            state = "idle"
        else:
            state = "offline"
        cv.create_text(36, 20, anchor="w", text=state, fill=TEXT, font=self.f12b)
        q = f"1 run · {h.get('waiting', '–')} wait" if online else "– run · – wait"
        cv.create_text(W - 20, 20, anchor="e", text=q, fill=DIM, font=self.f10)

        # SPEED — prefill/decode are mutually exclusive phases, shown as
        # adjacent cells; the active phase is bright, the other dim.
        ls9 = self.f9.metrics("linespace")
        ls30 = self.f30b.metrics("linespace")
        speed_y = 48
        label_y = speed_y + int(ls9 * 1.7)
        value_top = label_y + ls9 // 2 + 4
        sub_y = value_top + ls30 + ls9 // 2 + 3
        bar_y = sub_y + ls9 // 2 + 5
        subline_y = bar_y + 24
        cv.create_text(20, speed_y, anchor="w", text="SPEED", fill=DIM, font=self.f9)
        is_live = phase in ("prefill", "decode")
        accept = live.get("accept") or p.get("accept", 0)
        right_txt = "live" if is_live else "last turn"
        cv.create_text(W - 20, speed_y, anchor="e", text=right_txt,
                       fill=TEXT if is_live else DIM, font=self.f9)
        self._rrect(12, label_y - ls9, W - 12, bar_y + 10, 10,
                    fill="#17171a", outline="#26262b")
        cv.create_line(CELL_SPLIT, label_y - ls9 // 2, CELL_SPLIT, sub_y + ls9 // 2,
                       fill="#222228")

        prefill_rate = live.get("prefill_tok_s") or last.get("prefill_tok_s") \
            or p.get("prefill_tok_s", 0)
        decode_rate = live.get("decode_tok_s") or last.get("decode_tok_s") \
            or p.get("decode_tok_s", 0)
        prefill_done = live.get("prefill_done", 0)
        prefill_total = live.get("prefill_total", 0)
        reused = live.get("reused_tokens") or last.get("reused_tokens") \
            or p.get("reused", 0)
        generated = live.get("generated", 0) or last.get("generated_tokens", 0) \
            or p.get("generated", 0)

        prefill_sub = (f"{fmt_int(prefill_done)} / {fmt_int(prefill_total)} tok"
                       if prefill_total else
                       f"reused {fmt_tok(reused)}" if reused else "–")
        decode_sub = f"{fmt_int(generated)} tok"
        if accept:
            decode_sub += f" · accept {accept:.1f}×"
        self._speed_cell(20, "PREFILL", fmt_speed(prefill_rate, 0), prefill_sub,
                         phase == "prefill", label_y, value_top, sub_y,
                         dot_color=HOT if phase == "prefill" else "#3a3a40")
        self._speed_cell(CELL_SPLIT + 12, "DECODE", fmt_speed(decode_rate, 1),
                         decode_sub, phase == "decode", label_y, value_top, sub_y,
                         dot_color=RUN if phase == "decode" else "#3a3a40")
        if prefill_total:
            pct = 100.0 * prefill_done / prefill_total
            self._bar(20, bar_y, CELL_SPLIT - 32, pct,
                      fill_color=TEXT if phase == "prefill" else FAINT)

        ttft = live.get("ttft_s") or last.get("ttft_s") or p.get("ttft_s")
        elapsed = live.get("elapsed_s") if is_live else s.get("run_elapsed_s")
        if phase == "prefill":
            sub = f"prefilling {fmt_int(prefill_done)} tok · elapsed {elapsed:.1f}s"
        elif phase == "decode":
            sub = (f"tokens {fmt_int(generated)} · ttft {ttft:.2f}s · "
                   f"elapsed {elapsed:.1f}s") if ttft is not None and elapsed \
                else f"tokens {fmt_int(generated)} · elapsed –"
        else:
            sub = (f"tokens {fmt_int(generated) if generated else '–'} · "
                   f"ttft {ttft:.2f}s · elapsed {elapsed:.1f}s") \
                if ttft is not None and elapsed else \
                f"tokens {fmt_int(generated) if generated else '–'} · ttft – · elapsed –"
        cv.create_text(20, subline_y, anchor="w", text=self._fit(sub, self.f9, W - 40),
                       fill=DIM, font=self.f9)

        gpu_y = subline_y + 32
        sys_y = gpu_y + 100
        kv_y = sys_y + 66
        eng_y0 = kv_y + 30
        foot_y = eng_y0 + 42
        for sep_y in (gpu_y - 16, sys_y - 16, kv_y - 16):
            cv.create_line(20, sep_y, W - 20, sep_y, fill="#1c1c20")
        # GPU
        gname = f"{g.get('name','–')} {round(g.get('mem_total_mb',0)/1024)}GB" if g else "–"
        cv.create_text(20, gpu_y, anchor="w", text="GPU", fill=DIM, font=self.f10)
        cv.create_text(W - 20, gpu_y, anchor="e",
                       text=self._fit(gname, self.f10, W - 100),
                       fill="#c9c9cf", font=self.f10)
        if g:
            self._row(gpu_y + 20, "util", g["util"], f"{round(g['util'])}%")
            vp = 100 * g["mem_used_mb"] / max(g["mem_total_mb"], 1)
            self._row(gpu_y + 38, "vram", vp, f"{g['mem_used_mb']/1024:.1f}/{round(g['mem_total_mb']/1024)} GB")
            pp = 100 * g["power_w"] / g["power_limit_w"] if g["power_limit_w"] else 0
            self._row(gpu_y + 56, "power", pp, f"{round(g['power_w'])}/{round(g['power_limit_w'])} W", 80, 95)
            self._row(gpu_y + 74, "temp", 100 * g["temp_c"] / 95, f"{round(g['temp_c'])}°C", 80, 92)
        # SYSTEM
        sysd = s.get("sys") or {}
        cv.create_text(20, sys_y, anchor="w", text="SYSTEM", fill=DIM, font=self.f10)
        cv.create_text(W - 20, sys_y, anchor="e",
                       text=self._fit(sysd.get("cpu_name", "–"), self.f10, W - 110),
                       fill="#c9c9cf", font=self.f10)
        if sysd:
            self._row(sys_y + 20, "cpu", sysd["cpu_pct"], f"{round(sysd['cpu_pct'])}%")
            rp = 100 * sysd["ram_used_gb"] / sysd["ram_total_gb"] if sysd["ram_total_gb"] else 0
            self._row(sys_y + 38, "ram", rp, f"{sysd['ram_used_gb']:.1f}/{round(sysd['ram_total_gb'])} GB")
        # KV
        cv.create_text(20, kv_y, anchor="w", text="KV", fill=DIM, font=self.f10)
        ctx_used = live.get("ctx_used") if is_live else None
        if not ctx_used:
            ctx_used = s.get("kv_used") or p.get("ctx_used", 0)
        if s.get("max_ctx") and ctx_used:
            cv.create_text(W - 20, kv_y, anchor="e",
                           text=f"{fmt_tok(ctx_used)} / {fmt_tok(s['max_ctx'])}",
                           fill="#c9c9cf", font=self.f10)
            self._bar(20, kv_y + 14, W - 40, 100 * ctx_used / s["max_ctx"], 85, 97)
        # engine box
        eng = " ".join(x for x in [f"dense={b['dense']}" if b.get("dense") else "",
                                   f"expert={b.get('expert', '')}" if b.get("expert") else ""] if x) \
            or s.get("model_id") or "—"
        self._rrect(20, eng_y0, W - 20, eng_y0 + 26, 8, outline="#3a3a40")
        cv.create_text(28, eng_y0 + 13, anchor="w", text="engine", fill=DIM, font=self.f10)
        cv.create_text(W - 28, eng_y0 + 13, anchor="e", text=self._fit(eng, self.f10, W - 130),
                       fill=TEXT, font=self.f10)
        # foot rows
        kv_fmt = b.get("kv_fmt") or p.get("kv_fmt") or "–"
        self._kvrow(foot_y, "kv fmt", kv_fmt)
        spec = f"spec · {accept:.2f}/rnd" if accept else \
            ("none" if (live or last or p) else "–")
        self._kvrow(foot_y + 18, "spec", spec)
        reuse_mode = live.get("reuse") or p.get("reuse") or last.get("reuse", "")
        reuse = "–"
        if reuse_mode:
            reuse = "none" if reuse_mode == "none" \
                else f"{reuse_mode} ({fmt_tok(reused)})"
        self._kvrow(foot_y + 36, "reuse", reuse)
        self._kvrow(foot_y + 54, "vision", b.get("vision") or "–")

    def tick(self):
        snap = sm.S.snapshot()
        now = time.monotonic()
        if now - getattr(self, "_sys_at", 0.0) > 1.0 or not hasattr(self, "_sys"):
            self._sys = sm.system_stats()
            self._sys_at = now
        snap["sys"] = self._sys
        live = snap.get("live") or {}
        sig = (live.get("phase"), int(live.get("prefill_tok_s", 0)),
               int(live.get("decode_tok_s", 0)), live.get("generated", 0),
               live.get("prefill_done", 0), int(live.get("elapsed_s", 0) or 0),
               int(snap.get("run_elapsed_s") or 0),
               round(snap["gpu"].get("util", 0)), round(snap["gpu"].get("mem_used_mb", 0)),
               round(snap["sys"]["cpu_pct"]), round(snap["sys"]["ram_used_gb"] * 10),
               snap["health"].get("running"), snap["health"].get("waiting"))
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
    sw = root.winfo_screenwidth()
    root.geometry(f"+{sw - W - 24}+24")
    root.mainloop()


if __name__ == "__main__":
    main()

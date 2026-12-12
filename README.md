# seppia-monitor

Real-time monitoring widget for a running [Seppia](https://github.com/sfumato-ai/seppia)
engine: decode speed, acceptance, GPU/CPU/RAM, KV occupancy, and engine format
rows — in one small dark card.

**Native desktop widget (Tkinter, no browser):**

```bat
run_widget.bat
```

Borderless always-on-top window, drag to move, right-click for menu.
Stdlib-only Python (no dependencies). The backend polls:

- Seppia HTTP `/health` + `/v1/models` (state, queue, ctx capacity)
- Seppia stderr log tail (`[seppia:perf]` lines: accept rate, prefill/decode
  rates, reuse mode, KV format) and stdout banner (dense/expert formats)
- `nvidia-smi` as a persistent `-l 1` stream (util, VRAM, power, temp)
- Windows counters via ctypes (CPU %, RAM)

Redraws only when the snapshot changes; idle cost is a 4 Hz poll of cheap
in-process counters. A browser version (`seppia_monitor.py`, SSE at
<http://127.0.0.1:8390/>) shares the same backend and remains available.

## Run

```bash
python widget_tk.py [--api http://127.0.0.1:8003] [--err-log PATH] [--out-log PATH]
# or the browser build:
python seppia_monitor.py [--port 8390] [--host 127.0.0.1]
    [--api http://127.0.0.1:8003] [--err-log PATH] [--out-log PATH]
```

By default the log paths auto-discover the newest `*.err.log` / `*.log` under
`F:\AI\Seppa_improvements\` (adjust `--err-log`/`--out-log` if your Seppia
logs live elsewhere). The decode-speed number reflects the last completed
request's perf line; elapsed time ticks live while a request is running.

## Notes

- Read-only: the monitor never sends generation requests to the engine.
- GPU sampling uses a single persistent `nvidia-smi` process — no per-poll
  process spawns.

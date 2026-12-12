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

- Seppia HTTP `/health` + `/v1/models` + `/v1/stats` (state, queue, live
  prefill/decode progress: phase, done/total, generated, phase elapsed)
- Seppia stderr log tail (`[seppia:perf]` lines, fallback for older engines)
  and stdout banner (dense/expert formats)
- `nvidia-smi` as a persistent `-l 1` stream (util, VRAM, power, temp)
- Windows counters via ctypes (CPU %, RAM)

Prefill and decode are adjacent cells in one panel — the engine runs only
one phase at a time, so the active cell is bright (with a phase dot) and
the other dim. Speeds are live windowed rates computed from successive
`/v1/stats` progress samples, falling back to the last completed request
on engines without live progress. Layout positions are derived from font
metrics, so texts never overlap.

Efficiency: `run_widget.bat` probes for and enables CPython 3.14's `-X jit`
when available; polling adapts (fast while generating, lazy while idle);
the console-buffer fallback disables itself when `/v1/stats` progress is
fresh; redraws happen only when the rounded snapshot signature changes.
Measured idle cost is ~0.1s CPU per 10s. A browser version
(`seppia_monitor.py`, SSE at <http://127.0.0.1:8390/>) shares the same
backend and remains available.

## Run

```bash
python widget_tk.py [--api http://127.0.0.1:8003] [--err-log PATH] [--out-log PATH]
# or the browser build:
python seppia_monitor.py [--port 8390] [--host 127.0.0.1]
    [--api http://127.0.0.1:8003] [--err-log PATH] [--out-log PATH]
```

By default the log paths auto-discover the newest `*.err.log` / `*.log` under
`F:\AI\Seppa_improvements\` (adjust `--err-log`/`--out-log` if your Seppia
logs live elsewhere). Live speeds need an engine built with live
`/v1/stats` progress (seppia commit `ca74634` or later); older engines
fall back to last-turn values from logs/console.

## Notes

- Read-only: the monitor never sends generation requests to the engine.
- GPU sampling uses a single persistent `nvidia-smi` process — no per-poll
  process spawns.

# seppia-monitor

Real-time monitoring widget for a running [Seppia](https://github.com/sfumato-ai/seppia)
engine: decode speed, acceptance, GPU/CPU/RAM, KV occupancy, and engine format
rows — in one small dark card.

Stdlib-only Python (no dependencies). The backend polls:

- Seppia HTTP `/health` + `/v1/models` (state, queue, ctx capacity)
- Seppia stderr log tail (`[seppia:perf]` lines: accept rate, prefill/decode
  rates, reuse mode, KV format) and stdout banner (dense/expert formats)
- `nvidia-smi` as a persistent `-l 1` stream (util, VRAM, power, temp)
- Windows counters via ctypes (CPU %, RAM)

and pushes JSON snapshots to the page over Server-Sent Events (~4 Hz).
The page is a single embedded HTML file with vanilla JS — open it, done.

## Run

```bash
python seppia_monitor.py [--port 8390] [--host 127.0.0.1]
    [--api http://127.0.0.1:8003] [--err-log PATH] [--out-log PATH]
```

Then open <http://127.0.0.1:8390/>.

By default the log paths auto-discover the newest `*.err.log` / `*.log` under
`F:\AI\Seppa_improvements\` (adjust `--err-log`/`--out-log` if your Seppia
logs live elsewhere). The decode-speed number reflects the last completed
request's perf line; elapsed time ticks live while a request is running.

## Notes

- Read-only: the monitor never sends generation requests to the engine.
- GPU sampling uses a single persistent `nvidia-smi` process — no per-poll
  process spawns.

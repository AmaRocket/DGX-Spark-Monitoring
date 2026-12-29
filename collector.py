#!/usr/bin/env python3
"""Cluster node status collector.

Serves a small JSON status document over HTTP:
  - per-GPU temperature / utilization / memory (nvidia-smi)
  - uptime and load average
  - model health (GET /health on HEALTH_PORT; vLLM or SGLang)

Config via environment:
  LISTEN_HOST  bind address            (default 127.0.0.1)
  LISTEN_PORT  bind port               (default 8081)
  HEALTH_PORT  vLLM port to probe      (default 8100)
  CACHE_TTL    status refresh interval (default 1)
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN_HOST = os.environ.get("LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8081"))
HEALTH_PORT = int(os.environ.get("HEALTH_PORT", "8100"))
CACHE_TTL = float(os.environ.get("CACHE_TTL", "1"))


def gpu_stats(samples=2, interval=0.3):
    """Return list of per-GPU dicts, or [] if nvidia-smi is unavailable.

    Utilization is averaged over `samples` readings `interval` seconds apart,
    because the GB10 reports spiky per-instant utilization (0% right after a
    request finishes, 96% mid-inference).
    """
    if not shutil.which("nvidia-smi"):
        return []
    fmt = "index,name,temperature.gpu,utilization.gpu,memory.used,memory.total"
    utils = {}   # gpu index -> [util readings]
    last = {}    # gpu index -> last full reading
    for _ in range(samples):
        try:
            out = subprocess.run(
                ["nvidia-smi", f"--query-gpu={fmt}", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10, check=True,
            ).stdout
        except Exception:
            return []
        for line in out.strip().splitlines():
            p = [x.strip() for x in line.split(",")]
            if len(p) != 6:
                continue
            def num(v):
                try:
                    return float(v)
                except ValueError:
                    return 0.0
            idx, name, temp, util, mem_used, mem_total = p
            utils.setdefault(int(idx), []).append(num(util))
            last[int(idx)] = (name, num(temp), num(mem_used), num(mem_total))
        if len(last) > 1:
            time.sleep(interval)  # only between samples, never after the last one
    gpus = []
    for idx, (name, temp, mem_used, mem_total) in last.items():
        us = utils.get(idx, [])
        gpus.append({
            "index": idx,
            "name": name,
            "temp_c": temp,
            "util_pct": round(min(100.0, sum(us) / len(us)), 1) if us else 0.0,
            "mem_used_mib": mem_used,
            "mem_total_mib": mem_total,
        })
    return gpus


def power_draw_w():
    """Total board power draw in W (available on GB10 even when memory isn't)."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=power.draw", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
        vals = [float(x.strip()) for x in out.strip().splitlines() if x.strip()]
        return round(sum(vals), 1)
    except Exception:
        return None


def cpu_info():
    """CPU core count and rough utilization from load average."""
    cores = os.cpu_count() or 1
    try:
        with open("/proc/loadavg") as f:
            load1 = float(f.read().split()[0])
        return cores, min(100, round(100 * load1 / cores))
    except Exception:
        return cores, 0


def _proc_stat_cores():
    """Snapshot per-core (idle, total) jiffies from /proc/stat."""
    cores = {}
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("cpu") and line[3].isdigit():
                p = line.split()
                vals = [int(x) for x in p[1:9]]  # user..steal
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)  # idle + iowait
                cores[int(p[0][3:])] = (idle, sum(vals))
    return cores


def cpu_core_utils(sample_s=0.3):
    """Per-core utilization (%) from a short /proc/stat delta sample."""
    try:
        a = _proc_stat_cores()
        time.sleep(sample_s)
        b = _proc_stat_cores()
        out = []
        for i in sorted(a):
            di = b[i][0] - a[i][0]
            dt = b[i][1] - a[i][1]
            out.append(min(100, max(0, round(100 * (1 - di / dt)))) if dt > 0 else 0)
        return out
    except Exception:
        return []


def gpu_process_memory():
    """Total VRAM used by compute processes (GB10 has no per-GPU memory counter)."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=used_memory", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
        return sum(float(x.strip()) for x in out.strip().splitlines() if x.strip().isdigit())
    except Exception:
        return 0.0


def inference_process_running():
    """Return engine name if an inference worker holds the GPU, else None.

    Worker nodes have no API port, so the GPU compute process is the only signal.
    """
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,process_name", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout.lower()
        if "vllm" in out:
            return "vllm"
        if "sglang" in out:
            return "sglang"
    except Exception:
        pass
    return None


def _spbm_hwmon_dir(base="/sys/class/hwmon"):
    """The SPBM board power controller's hwmon dir, or None if the driver
    (dgx_spbm_power / community spbm) is not loaded.

    Matched by the hwmon `name` attribute, never by instance number —
    hwmonN renumbers across boots.
    """
    try:
        for h in sorted(os.listdir(base)):
            d = os.path.join(base, h)
            try:
                with open(os.path.join(d, "name")) as f:
                    name = f.read().strip().lower()
            except OSError:
                continue
            if "spbm" in name:
                return d
    except OSError:
        pass
    return None


def _read_labeled_rails(hwdir, prefix, scale):
    """prefix<N>_input / prefix<N>_label pairs -> {label: value} in `scale` units."""
    rails = {}
    try:
        names = os.listdir(hwdir)
    except OSError:
        return rails
    for f in names:
        m = re.match(rf"^{prefix}(\d+)_input$", f)
        if not m:
            continue
        try:
            with open(os.path.join(hwdir, f"{prefix}{m.group(1)}_label")) as fh:
                label = fh.read().strip()
        except OSError:
            label = f"{prefix}{m.group(1)}"
        if not label:
            label = f"{prefix}{m.group(1)}"
        try:
            with open(os.path.join(hwdir, f)) as fh:
                rails[label] = round(float(fh.read().strip()) * scale, 3)
        except (OSError, ValueError):
            continue
    return rails


def spbm_power_rails(hwdir=None):
    """Full-board power rails from the SPBM controller, in watts.

    {label: W} from power*_label / power*_input (uW -> W), plus
    {"_limits": {label: W}} from power*_rated / power*_max. {} when the
    driver is not loaded — the doc shape stays stable either way.

    Energy-counter deltas (exact interval-average watts) are NOT computed
    here: this collector runs as a one-shot probe when piped over SSH, so
    it has no previous sample to delta against. scripts/
    spark_power_monitor.py does that when you need it; here the
    instantaneous rails are the story.
    """
    d = hwdir or _spbm_hwmon_dir()
    if d is None:
        return {}
    out = {}
    try:
        powers = _read_labeled_rails(d, "power", 1e-6)
        # Skip auto-generated names ("power7") — only labeled rails tell a story.
        out.update({k: v for k, v in powers.items()
                    if not re.match(r"^power\d+$", k)})
        limits = {}
        for f in os.listdir(d):
            m = re.match(r"^power(\d+)_(rated|max|cap)$", f)
            if not m:
                continue
            lab_file = os.path.join(d, f"power{m.group(1)}_label")
            try:
                with open(lab_file) as fh:
                    label = fh.read().strip()
            except OSError:
                label = f"power{m.group(1)}"
            try:
                with open(os.path.join(d, f)) as fh:
                    limits[label] = round(float(fh.read().strip()) * 1e-6, 3)
            except (OSError, ValueError):
                continue
        if limits:
            out["_limits"] = limits
    except Exception:
        # Telemetry must never break the node doc; an unreadable controller
        # is simply absent from the output.
        return {}
    return out


def model_status():
    """Probe vLLM /health and /v1/models; return status dict."""
    status = {"healthy": False, "role": "api", "models": []}
    auth = []
    key = os.environ.get("VLLM_API_KEY")
    if key:
        auth = ["-H", f"Authorization: Bearer {key}"]
    try:
        r = subprocess.run(
            ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
             "--max-time", "5", f"http://localhost:{HEALTH_PORT}/health"],
            capture_output=True, text=True, timeout=10,
        )
        status["healthy"] = r.stdout.strip() == "200"
    except Exception:
        pass
    if status["healthy"]:
        try:
            r = subprocess.run(
                ["curl", "-s", "--max-time", "6", *auth,
                 f"http://localhost:{HEALTH_PORT}/v1/models"],
                capture_output=True, text=True, timeout=10,
            )
            status["models"] = [m.get("id") for m in json.loads(r.stdout).get("data", [])]
        except Exception:
            pass
    engine = inference_process_running()
    if not status["healthy"] and engine:
        # Worker node: inference compute process holds VRAM but no local API server.
        status["healthy"] = True
        status["role"] = "worker"
        status["engine"] = engine
    return status


def collect():
    with open("/proc/uptime") as f:
        uptime_s = float(f.read().split()[0])
    with open("/proc/loadavg") as f:
        load = f.read().split()[:3]
    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            if k in ("MemTotal", "MemAvailable"):
                mem[k] = round(float(v.split()[0]) / 1048576, 2)  # GiB
    cores, cpu_pct = cpu_info()
    return {
        "cpu_cores": cores,
        "cpu_util_pct": cpu_pct,
        "cpu_core_utils": cpu_core_utils(),
        "power_w": power_draw_w(),
        "hostname": os.uname().nodename,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "uptime_s": uptime_s,
        "load": [float(x) for x in load],
        "mem_total_gib": mem.get("MemTotal"),
        "mem_available_gib": mem.get("MemAvailable"),
        "gpus": gpu_stats(),
        "gpu_proc_mem_mib": gpu_process_memory(),
        "power_rails": spbm_power_rails(),
        "model": model_status(),
    }


_cache_lock = threading.Lock()
_cache = {"ts": 0.0, "data": None, "refreshing": False}


def collect_cached():
    """Return cached collect() output, never blocking on a refresh.

    If the cache is older than CACHE_TTL, a background thread rebuilds it
    while callers keep getting the previous snapshot; a burst of requests
    triggers at most one refresh. This keeps every HTTP reply fast even
    though a refresh itself takes a second or more (nvidia-smi sampling).
    """
    with _cache_lock:
        now = time.time()
        stale = _cache["data"] is None or now - _cache["ts"] >= CACHE_TTL
        if stale and not _cache["refreshing"]:
            _cache["refreshing"] = True
            threading.Thread(target=_refresh_cache, daemon=True).start()
        if _cache["data"] is None:
            # Cold start: nothing to serve yet, so wait for the first collect().
            pass
        return _cache["data"] or {"error": "collecting, first refresh in progress"}


def _refresh_cache():
    try:
        data = collect()
        with _cache_lock:
            _cache["data"] = data
            _cache["ts"] = time.time()
    finally:
        with _cache_lock:
            _cache["refreshing"] = False


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/":
            self.send_error(404)
            return
        try:
            body = json.dumps(collect_cached()).encode()
            self.send_response(200)
        except Exception as e:
            body = json.dumps({"error": str(e)}).encode()
            self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__" and os.environ.get("COLLECTOR_SERVER", "1") != "0":
    # COLLECTOR_SERVER=0 lets aggregate.py reuse this file as a one-shot
    # remote probe (piped to `python3 -`, where __name__ is still
    # "__main__") without starting the HTTP server.
    ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler).serve_forever()

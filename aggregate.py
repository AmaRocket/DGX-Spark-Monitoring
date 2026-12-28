#!/usr/bin/env python3
"""Head-node cluster aggregator.

Runs on ONE node (the head). Discovers the cluster's nodes, scrapes metrics
from each over SSH (piping collector.py to the remote python3 — no install
on workers), and serves the dashboard plus a JSON API from a single port.

Endpoints:
  /               the dashboard (web/index.html)
  /config.js      dashboard config generated from discovery (no hand-editing)
  /api/nodes      aggregated status of every node
  /api/<node>     per-node status doc (same schema as collector.py)
  /api/history    long-range metric series (?metric=gpu&node=X&hours=24)

Node discovery, in order of precedence:
  1. NODES env var (comma/space separated, "user@host" allowed)
  2. nodes.txt next to this script (one host per line, # comments)
  3. Slurm (sinfo) when a scheduler is present
  4. Tailscale peers when tailscale is running
  5. Port-22 sweep of the local /24 (best effort)

Config via environment:
  LISTEN_PORT   dashboard/API port          (default 8080)
  SSH_USER      user for ssh connections    (default: current user)
  API_PORT      inference API port probed on each node (default 8000)
  NODES         explicit node list, overrides discovery
  CACHE_TTL     scrape interval in seconds  (default 1)
  REDISCOVER_S  re-discovery interval       (default 300)

History (see history.py): every scrape is logged to a local SQLite file —
raw samples for an hour, 1-minute min/avg/max rollups for 90 days — and
served back by /api/history for long-range charts.
  HISTORY_DB              sqlite file path      (default: history.db next to this file)
  HISTORY_RAW_S           raw-sample retention  (default 3600)
  HISTORY_RETENTION_DAYS  rollup retention      (default 90)
  HISTORY_ENABLED         set to 0 to disable   (default on)
"""
import json
import os
import re
import shlex
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote

import history

LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8080"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
SSH_USER = os.environ.get("SSH_USER", "")
API_PORT = os.environ.get("API_PORT", "8000")
NODES_CONF = os.environ.get("NODES", "")
CACHE_TTL = float(os.environ.get("CACHE_TTL", "1"))
REDISCOVER_S = float(os.environ.get("REDISCOVER_S", "300"))
HERE = os.path.dirname(os.path.abspath(__file__))

ENGINE_LABELS = {"vllm": "vLLM", "sglang": "SGLang"}

# collector.py doubles as the remote probe: its module level only defines
# functions, the HTTP server is behind `if __name__ == "__main__"`. Appending
# a driver line turns it into a one-shot metric probe that prints JSON.
with open(os.path.join(HERE, "collector.py")) as _f:
    REMOTE_PAYLOAD = _f.read() + "\nimport json\nprint(json.dumps(collect()))\n"


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------

def _run(cmd, timeout=10):
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, check=True).stdout


def explicit_nodes():
    """Node list from the environment or nodes.txt, or None."""
    if NODES_CONF.strip():
        return [n for n in re.split(r"[,\s]+", NODES_CONF.strip()) if n]
    f = os.path.join(HERE, "nodes.txt")
    if os.path.isfile(f):
        with open(f) as fh:
            lines = [l.split("#", 1)[0].strip() for l in fh]
        nodes = [l for l in lines if l]
        if nodes:
            return nodes
    return None


def slurm_nodes():
    """All non-down Slurm nodes, or None when no scheduler is present."""
    try:
        out = _run(["sinfo", "-hN", "-o", "%N",
                    "-t", "idle,mixed,allocated,drained,completing"])
    except Exception:
        return None
    names = sorted({n for l in out.splitlines() for n in
                    re.split(r"[,\s]+", l.strip()) if n}, key=natural_key)
    return names or None


def tailscale_nodes():
    """Self + all peers known to tailscale, or None when tailscale is absent."""
    try:
        out = _run(["tailscale", "status", "--json"])
    except Exception:
        return None
    try:
        peers = json.loads(out).get("Peer", {})
    except ValueError:
        return None
    names = {p.get("HostName", "").split(".")[0] for p in peers.values()}
    names.discard("")
    return natural_sort(names) or None


def subnet_nodes():
    """Best-effort sweep of the local /24 for hosts answering on port 22."""
    subnet = _local_subnet()
    if subnet is None:
        return None
    hosts = [str(h) for h in subnet.hosts()]
    found = []
    def probe(ip):
        try:
            s = socket.create_connection((ip, 22), timeout=0.4)
            s.close()
            return ip
        except OSError:
            return None
    with ThreadPoolExecutor(max_workers=64) as ex:
        found = [r for r in ex.map(probe, hosts) if r]
    return natural_sort(found) or None


def _local_subnet():
    try:
        out = _run(["hostname", "-I"])
        ip = out.split()[0]
    except Exception:
        return None
    try:
        return ipaddress.ip_network(f"{ip}/24", strict=False)
    except ValueError:
        return None


def natural_key(s):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


def natural_sort(names):
    return sorted(set(names), key=natural_key)


def discover_nodes():
    """Explicit config first, then auto-detection chains. Always includes
    this host when auto-detecting (the head is part of the cluster)."""
    explicit = explicit_nodes()
    if explicit:
        return explicit
    for source in (slurm_nodes, tailscale_nodes):
        nodes = source()
        if nodes:
            return nodes
    nodes = subnet_nodes()
    if not nodes:
        nodes = []
    me = os.uname().nodename.split(".")[0]
    if me not in nodes:
        nodes.append(me)
    return nodes


# --------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------

LOCAL_NAMES = {os.uname().nodename.split(".")[0],
               socket.gethostname().split(".")[0]}


def display_name(node):
    """Name used in the dashboard and API for a node spec (user@host)."""
    return node.split("@")[-1].split(".")[0]


def is_local(node):
    return display_name(node) in LOCAL_NAMES or node in ("localhost", "127.0.0.1")


def ssh_collect(node):
    """Scrape one node over SSH; returns the collector.py JSON doc."""
    target = node if "@" in node else (f"{SSH_USER}@{node}" if SSH_USER else node)
    env = f"HEALTH_PORT={API_PORT} COLLECTOR_SERVER=0"
    key = os.environ.get("VLLM_API_KEY")
    if key:
        env += f" VLLM_API_KEY={shlex.quote(key)}"
    cmd = ["ssh",
           "-o", "BatchMode=yes",
           "-o", "ConnectTimeout=5",
           "-o", "StrictHostKeyChecking=accept-new",
           "-o", "ControlMaster=auto",
           "-o", "ControlPersist=300",
           "-o", "ControlPath=" + os.path.expanduser("~/.ssh/cluster-status-%C"),
           target, f"env {env} python3 -"]
    r = subprocess.run(cmd, input=REMOTE_PAYLOAD, capture_output=True,
                       text=True, timeout=25)
    if r.returncode != 0:
        msg = (r.stderr or "").strip().splitlines()
        raise RuntimeError(msg[-1] if msg else f"ssh exited {r.returncode}")
    # MOTD/warnings can precede the JSON doc; take the last parseable line.
    for line in reversed(r.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            doc = json.loads(line)
            doc["hostname"] = display_name(node)
            return doc
    raise RuntimeError("no JSON in remote output")


def local_collect():
    import collector
    doc = collector.collect()
    return doc


def collect_node(node):
    if is_local(node):
        return local_collect()
    return ssh_collect(node)


# --------------------------------------------------------------------------
# Refresh loop + cache
# --------------------------------------------------------------------------

_nodes = []
_cache_lock = threading.Lock()
_cache = {}   # display name -> {"ts": float, "data": dict | None, "error": str|None}


def refresh_once():
    def one(node):
        name = display_name(node)
        try:
            doc = collect_node(node)
            history.record(name, doc)   # long-term log; safe no-op if disabled
            with _cache_lock:
                _cache[name] = {"ts": time.time(), "data": doc, "error": None}
        except Exception as e:
            with _cache_lock:
                # Keep last good data if present, but surface the error.
                prev = _cache.get(name, {})
                _cache[name] = {"ts": prev.get("ts", time.time()),
                                "data": prev.get("data"), "error": str(e)}
    with ThreadPoolExecutor(max_workers=max(4, len(_nodes))) as ex:
        ex.map(one, _nodes)


def refresh_loop():
    global _nodes
    last_discovery = 0.0
    while True:
        now = time.time()
        if now - last_discovery >= REDISCOVER_S:
            nodes = discover_nodes()
            with _cache_lock:
                for n in nodes:
                    _cache.setdefault(display_name(n), {"ts": 0, "data": None,
                                                        "error": "waiting for first scrape"})
            _nodes = nodes
            last_discovery = now
        refresh_once()
        time.sleep(CACHE_TTL)


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

def head_first(nodes):
    """Order nodes head-first (the one serving the inference API), natural sort after."""
    heads, workers = [], []
    for n in nodes:
        entry = _cache.get(n, {})
        doc = entry.get("data") or {}
        model = doc.get("model") or {}
        (heads if model.get("role") == "api" and model.get("healthy") else workers).append(n)
    return heads + workers


def config_js():
    with _cache_lock:
        snapshot = {k: dict(v) for k, v in _cache.items()}
    nodes = head_first([k for k in snapshot])
    entries = []
    engine = ""
    for n in nodes:
        doc = (snapshot[n].get("data") or {})
        model = doc.get("model") or {}
        if not doc:
            role = ""   # not scraped yet — leave undetected
        else:
            role = "head" if model.get("role") == "api" and model.get("healthy") else "worker"
        engine = engine or ENGINE_LABELS.get(model.get("engine", ""), "")
        entries.append({"name": n, "role": role})
    title = os.environ.get("CLUSTER_NAME", socket.gethostname().split(".")[0])
    cfg = {"title": title,
           "clusters": [{"name": title, "engine": engine, "nodes": entries}]}
    body = ("// Auto-generated by aggregate.py — do not edit.\n"
            "window.DASHBOARD_CONFIG = " + json.dumps(cfg, indent=2) + ";\n")
    return body.encode()


def index_html():
    with open(os.path.join(HERE, "web", "index.html"), "rb") as f:
        return f.read()


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        try:
            # Also serve under /status/ so a funnel/proxy mounting that path
            # works with the dashboard's relative <script src="config.js">.
            if path in ("/", "/index.html", "/status", "/status/",
                        "/status/index.html"):
                self._send(200, index_html(), "text/html; charset=utf-8")
            elif path in ("/config.js", "/status/config.js"):
                self._send(200, config_js(), "application/javascript")
            elif path == "/api/nodes":
                with _cache_lock:
                    snapshot = {k: dict(v) for k, v in _cache.items()}
                out = {"cluster": os.environ.get("CLUSTER_NAME",
                                                 socket.gethostname().split(".")[0]),
                       "nodes": {}}
                for n in head_first(list(snapshot)):
                    entry = snapshot[n]
                    out["nodes"][n] = (entry["data"] if entry.get("data")
                                       else {"error": entry.get("error") or "collecting"})
                self._send(200, json.dumps(out).encode(), "application/json")
            elif path == "/api/history":
                qs = parse_qs(self.path.split("?", 1)[-1])
                metric = qs.get("metric", ["gpu"])[0]
                node = qs.get("node", [None])[0]
                try:
                    hours = float(qs.get("hours", ["6"])[0])
                except ValueError:
                    hours = 6.0
                out = history.query(metric=metric, node=node, hours=hours)
                out["cluster"] = os.environ.get(
                    "CLUSTER_NAME", socket.gethostname().split(".")[0])
                self._send(200, json.dumps(out).encode(), "application/json")
            elif path.startswith("/api/"):
                name = unquote(path[len("/api/"):]).rstrip("/")
                with _cache_lock:
                    entry = _cache.get(name)
                if entry is None:
                    self._send(404, json.dumps({"error": "unknown node"}).encode(),
                               "application/json")
                elif entry.get("data"):
                    self._send(200, json.dumps(entry["data"]).encode(),
                               "application/json")
                else:
                    self._send(502, json.dumps(
                        {"error": entry.get("error") or "collecting"}).encode(),
                        "application/json")
            else:
                self.send_error(404)
        except BrokenPipeError:
            pass
        except Exception as e:
            try:
                self._send(500, json.dumps({"error": str(e)}).encode(),
                           "application/json")
            except Exception:
                pass

    def log_message(self, *args):
        pass


def main():
    os.environ.setdefault("HEALTH_PORT", API_PORT)
    history.start()   # long-term metric log (no-op when HISTORY_ENABLED=0)
    threading.Thread(target=refresh_loop, daemon=True).start()
    print(f"cluster aggregator on 0.0.0.0:{LISTEN_PORT} — dashboard at "
          f"http://<this-host>:{LISTEN_PORT}/")
    if history.ENABLED:
        print(f"metric history in {history.DB_PATH} "
              f"(1s raw for {history.RAW_TTL_S / 3600:.0f}h, "
              f"{history.ROLLUP_S}s rollups for {history.RETENTION_DAYS:.0f} days)")
    ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()

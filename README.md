# Cluster Status Dashboard
![img.png](img.png)
A dependency-free status dashboard for small GPU clusters: a per-node Python
metrics collector, a static HTML/JS dashboard, and the nginx/systemd glue to
serve them. No frameworks, no build step, no external services.

## Components

| File | Purpose | Runs on |
|---|---|---|
| `collector.py` | Per-node HTTP collector serving a JSON status doc (GPU temp/util/mem, CPU, load, uptime, model health) | Every node |
| `install.sh` | Idempotent installer: deploys the collector, writes the systemd unit, prints the nginx snippet | Every node |
| `web/index.html` | Single-page dashboard (tiles, trend chart, per-node rows) | Funnel node |
| `web/config.js` | Cluster-specific dashboard config (cluster name, node list) — gitignored | Funnel node |
| `systemd/`, `nginx/` | Reference templates | — |

## Configuration

Everything cluster-specific lives outside the code:

- **Secrets** go in an env file (default `/etc/cluster-status/collector.env`,
  see `.env.example`), loaded by the systemd unit via `EnvironmentFile`.
  Currently only `VLLM_API_KEY` (optional — needed only if your inference
  server requires auth).
- **Dashboard config** goes in `web/config.js` (copy from
  `web/config.js.example`): a list of clusters, each with a name, an engine
  label (vLLM / SGLang — display only) and its node list. Cluster headers on
  the dashboard are clickable to collapse/expand their nodes.
- **Ports/hostname** are env vars to `install.sh`:
  `NODE_NAME`, `HEALTH_PORT`, `LISTEN_HOST`, `LISTEN_PORT`, `ENV_FILE`.

## Deploy

On each node:

```bash
sudo NODE_NAME=node-1 ./install.sh
```

On the funnel (public-facing) node, also:

```bash
cp web/config.js.example web/config.js   # edit: cluster name + node list
sudo cp web/index.html web/config.js /var/www/cluster-status/
```

Then add the generated nginx snippet (also in
`nginx/cluster-status-snippet.conf.template`) to the server block that
publishes the dashboard, one `location /api/<node>` per node.

The dashboard is served at `https://<funnel-host>/status/`.

## Production deployment notes

The reference deployment monitors multiple clusters from a single dashboard:

- **Cluster A** (SGLang): head node + worker node
- **Cluster B** (vLLM): head node + worker node
- A standalone GPU workstation as a single-node cluster

The dashboard is served from the head node of cluster A: an nginx router on a
loopback port serves the static dashboard and proxies `/api/<node>` to each
collector's bind address. The public surface is a Tailscale funnel that mounts
`/status` and `/api` onto that router (specific hostnames and IPs are
tailnet-private and intentionally not documented here).

| Node | Role | Collector bind | Port |
|---|---|---|---|
| cluster A head | dashboard host | 127.0.0.1 | 8082 |
| cluster A worker | worker | <tailnet-ip> | 8081 |
| cluster B head | head | <tailnet-ip> | 8081 |
| cluster B worker | worker | <tailnet-ip> | 8081 |
| workstation | standalone | <tailnet-ip> | 8081 |

The collector auto-detects the inference engine (vLLM or SGLang) from the GPU
compute process on worker nodes; the engine label in `config.js` is used for
the cluster header.

### Dashboard behavior

- Datapoints refresh every **5 s**; the trend chart keeps ~5 minutes of
  history (61 points).
- Node rows are styled like the nvidia-smi dashboard: **donut rings** for
  CPU / memory / GPU utilization, a **per-core CPU heatmap** (one
  green→amber→red square per logical core, with a gradient scale), and
  Device Temp / Power / Uptime chips on the right.
- Cluster headers are **clickable** to collapse/expand their node rows.
  Collapsed clusters are also removed from the trend chart and legend (a
  "N hidden" note appears instead). Collapse state is remembered per browser
  via `localStorage`.
- A cluster overview tile strip at the top stays visible even when a cluster
  section is collapsed.

To add a node: run `install.sh` on it (bind to its tailnet IP), then add a
matching `location /api/<node>` block to the nginx router on the dashboard
host and list the node in its cluster in `config.js`. To add a whole new
cluster, append another entry to the `clusters` list in the same file — no
code changes needed.

## API

Each collector answers `GET /` on `LISTEN_HOST:LISTEN_PORT` with a JSON doc:

```json
{
  "hostname": "node-1", "uptime_s": 86400, "load": [0.1, 0.2, 0.2],
  "cpu_cores": 16, "cpu_util_pct": 12, "cpu_core_utils": [5, 8, 3],
  "power_w": 42.0,
  "mem_total_gib": 128.0, "mem_available_gib": 96.0,
  "gpus": [{"index": 0, "name": "GPU", "temp_c": 55, "util_pct": 30,
            "mem_used_mib": 1024, "mem_total_mib": 8192}],
  "gpu_proc_mem_mib": 1024,
  "model": {"healthy": true, "role": "api", "models": ["my-model"]}
}
```

`cpu_core_utils` is the per-core CPU utilization (%) measured over a short
`/proc/stat` delta on each request (one entry per logical core); the dashboard
renders it as the CPU heatmap.

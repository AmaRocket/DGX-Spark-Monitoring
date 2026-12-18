# Cluster Status Dashboard
![img.png](img.png)
A dependency-free status dashboard for small GPU clusters. Install it on the
head node with one command and it discovers every node in the cluster, scrapes
their metrics over SSH, and serves a live dashboard — no per-node install, no
nginx, no config file editing.

## Quick start (automated)

On the head node:

```bash
git clone <this-repo> && cd <this-repo>
sudo ./install.sh --head
```

That's it. The aggregator auto-discovers the cluster's nodes (Slurm →
tailscale → local /24 sweep), SSHes to each one, and serves the dashboard at
`http://<head-node>:8080/`. Worker nodes need nothing but SSH access
(key-based, from the head) and `python3`.

To pin the node list instead of auto-discovering, put one host per line in a
`nodes.txt` next to `install.sh` (see `nodes.txt.example`, `user@host` allowed)
or set `NODES="spark-3 spark-4 spark-1 spark-2"`.

Environment overrides for `--head` mode:

| Var | Meaning | Default |
|---|---|---|
| `HEAD_PORT` | dashboard/API port | `8080` |
| `SSH_USER` | user for SSH to workers | current user |
| `API_PORT` | inference API port probed on each node | `8000` |
| `NODES` | explicit node list (disables discovery) | — |
| `VLLM_API_KEY` | sent to `/v1/models` if your server needs auth | — |

## Components

| File | Purpose | Runs on |
|---|---|---|
| `aggregate.py` | Head-node aggregator: node discovery, SSH scraping, serves dashboard + JSON API | Head node |
| `collector.py` | Metric collection logic. Runs in-process on the head and is piped over SSH (`python3 - < collector.py`) as the remote probe — one source of truth for both paths | Head (and transiently on workers) |
| `install.sh` | `--head`: automated one-node install. Without flags: legacy per-node collector install | Head / every node |
| `web/index.html` | Single-page dashboard (tiles, trend chart, per-node rows) | Served by the aggregator |
| `nodes.txt.example` | Optional explicit node list template | Head node |
| `systemd/`, `nginx/` | Reference templates for the legacy per-node setup | — |

## How the automation works

- **Discovery** — the aggregator tries, in order: an explicit `NODES` list or
  `nodes.txt`; Slurm (`sinfo`) when a scheduler is present; tailscale peers;
  finally a port-22 sweep of the local /24 (best effort). The head node itself
  is always included and collected in-process. Discovery re-runs every
  5 minutes, so new nodes appear without a restart (refresh the browser page
  to see them).
- **Scraping** — every second, the aggregator runs `collector.py` on each node
  by piping it to the remote `python3` over SSH (persistent ControlMaster
  connections keep this cheap). Each node returns the same JSON doc the
  per-node collector serves: GPU temp/util/mem, power, CPU + per-core
  utilization, load, uptime, and inference model health (vLLM/SGLang).
- **Roles** — the node whose OpenAI-compatible API answers on `API_PORT` is
  labelled `head`; nodes running a vLLM/SGLang compute process are labelled
  `worker`. The dashboard's `config.js` is generated from this on the fly —
  there is nothing to hand-edit.
- **Serving** — one port serves everything: `/` the dashboard, `/config.js`
  the generated config, `/api/<node>` per-node JSON, `/api/nodes` the whole
  cluster. To publish externally (e.g. a tailscale funnel), just route `/` and
  `/api` to the aggregator — no nginx needed.



## Legacy per-node deployment

The automated head-node aggregator above is the recommended path. The
components below describe the original per-node setup (a collector daemon on
every node plus nginx routing), which still works and gives you per-node
nginx locations instead of a single aggregator port.

### Configuration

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

The reference deployment monitors one 4-node DGX Spark cluster running
GLM-5.3-Flash on a switchless ring (vLLM TP=RING4):

- **spark-3** — head (rank 0), serves the OpenAI-compatible API on **:8002**
- **spark-4, spark-1, spark-2** — ring workers (vLLM compute processes, no local API)

The dashboard is served from spark-1: an nginx router on `127.0.0.1:8090`
serves the static dashboard and proxies `/api/<node>` to each collector
(spark-1's own collector binds `127.0.0.1:8082`; the other three bind their
tailscale IP on `:8081`). The public surface is a Tailscale funnel mounting
`/status` and `/api` onto that router.

| Node | Role | Collector bind | Port | HEALTH_PORT |
|---|---|---|---|---|
| spark-1 | dashboard host + worker | 127.0.0.1 | 8082 | 8002 |
| spark-2 | worker | <tailscale-ip> | 8081 | 8002 |
| spark-3 | head (API) | <tailscale-ip> | 8081 | 8002 |
| spark-4 | worker | <tailscale-ip> | 8081 | 8002 |

- All collectors probe the ring engine on **:8002** (`HEALTH_PORT` in the
  systemd unit). The spark-3 unit loads `VLLM_API_KEY` from
  `/etc/cluster-status/collector.env` so `/v1/models` returns the served model
  id; worker nodes need no key — they are classified via the vLLM GPU compute
  process.
- Funnel config on spark-1 (`sudo tailscale funnel status`): exactly two
  mounts, `/api` and `/status`, both → `http://127.0.0.1:8090`. Path mounts
  need `--set-path`; a bare target replaces the whole config:

  ```bash
  sudo tailscale funnel --bg --https=443 --set-path=/api http://127.0.0.1:8090/api
  sudo tailscale funnel --bg --https=443 --set-path=/status http://127.0.0.1:8090/status
  ```

- Dashboard node list: a single cluster (`RATAMAHATA`, engine vLLM) in
  `/var/www/cluster-status/config.js` on spark-1 — spark-3 (head), then
  spark-4, spark-1, spark-2 in ring/rank order.

The collector auto-detects the inference engine (vLLM or SGLang) from the GPU
compute process on worker nodes; the engine label in `config.js` is used for
the cluster header.

### Dashboard behavior

- Datapoints refresh every **1 s** (like `nvtop`'s default update
  interval); the trend chart keeps ~5 minutes of rolling history
  (301 points). It shows GPU utilization over the last 2 minutes by
  default; clicking the **Temp / Power / Uptime** chip on any node card
  switches the chart to that metric over the last 5 minutes (click the
  active chip again to return to GPU). Collectors serve a cached snapshot
  that is rebuilt in the background once per second, so replies stay fast
  while fresh metrics are collected.
- Node rows are styled like the nvidia-smi dashboard: **donut rings** for
  CPU / memory / GPU utilization, a **per-core CPU heatmap** (one
  lime-green→amber→red square per logical core, with a gradient scale), and
  Device Temp / Power / Uptime chips on the right. Rows are fluid: on narrow
  (phone) screens the chips and rings reflow under the node name instead of
  overflowing the card.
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

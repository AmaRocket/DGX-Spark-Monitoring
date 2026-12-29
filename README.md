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
sudo CLUSTER_NAME=RATAMAHATA ./install.sh --head
```

That's it. The aggregator auto-discovers the cluster's nodes (Slurm →
tailscale → local /24 sweep), SSHes to each one, and serves the dashboard at
`http://<head-node>:8080/`. Worker nodes need nothing but SSH access
(key-based, from the head) and `python3`.

To pin the node list instead of auto-discovering, put one host per line in a
`nodes.txt` next to `install.sh` (see `nodes.txt.example`, `user@host` allowed)
or set `NODES="node-1 node-2 node-3"`.

Environment overrides for `--head` mode:

| Var | Meaning | Default |
|---|---|---|
| `HEAD_PORT` | dashboard/API port | `8080` |
| `LISTEN_HOST` | bind address | `127.0.0.1` |
| `SSH_USER` | user for SSH to workers | current user |
| `API_PORT` | inference API port probed on each node | `8000` |
| `NODES` | explicit node list (disables discovery) | — |
| `CLUSTER_NAME` | dashboard title / cluster name | head node's hostname |
| `VLLM_API_KEY` | sent to `/v1/models` if your server needs auth | — |
| `HISTORY_DB` | SQLite file for the metric history | `/opt/cluster-status/history.db` |
| `HISTORY_RAW_S` | how long raw 1s samples are kept | `3600` (1h) |
| `HISTORY_RETENTION_DAYS` | how long 1-minute rollups are kept | `90` |
| `HISTORY_ENABLED` | set to `0` to turn history logging off | `1` |

Every scrape is logged by the aggregator (see `history.py`): raw samples for
an hour, then 1-minute min/avg/max rollups for 90 days — roughly 130k rows
per node for the full window, a few MB of SQLite. Nothing is installed on
workers; history lives entirely on the head node.

The aggregator binds to **localhost only** by default — it is not reachable
from the LAN or tailnet directly. The intended public surface is a reverse
proxy in front of it (e.g. a Tailscale funnel):

```bash
sudo tailscale funnel --bg --https=443 --set-path=/status http://127.0.0.1:8080/
```

One mount is enough: funnel path mounts strip the prefix, so the aggregator's
`/` (dashboard) and `/api/*` are both reachable under `/status/`, and the
dashboard JS fetches `api/<node>` relative to `/status/`.

Set `LISTEN_HOST=0.0.0.0` instead if you want it reachable without a proxy.

## Full-system power telemetry (no nvidia-smi)

`scripts/spark_power_monitor.py` reads power straight from sysfs instead of
`nvidia-smi`, so it keeps working when the driver/CLI does not, and it sees
rails `nvidia-smi` never exposes:

- **SPBM board controller** (`dgx_spbm_power` / `spbm*` hwmon, discovered by
  `name` — never a hardcoded `hwmonN`): per-rail watts for `dc_input` (full DC
  input), `sys_total` (whole board incl. ConnectX-7, NVMe, fans), `soc_pkg`,
  `cpu_gpu`, `gpu`, `dla`, `cpu_p`/`cpu_e`, `vcore`, `prereg`, and the
  `pl1`/`pl2`/`syspl1`/`syspl2` limits. Instantaneous watts come from
  `power*_input` (µW); exact interval-average watts come from
  `energy*_input` counter deltas over `--interval`, with 32-bit wraparound
  handled. A built-in cross-check warns if the two disagree by an order of
  magnitude (the hwmon ABI says energy is µJ, the SPBM driver is assumed to
  report mJ — the check makes a wrong unit assumption visible instead of
  silently wrong).
- **Everything else in sysfs**: all other `hwmon` devices and
  `/sys/class/power_supply/*` are scanned for extra voltage/current/power
  rails (NVMe, board sensors).
- **ConnectX-7**: `mlx5_core` netdevs are auto-discovered; link state/speed,
  RDMA port counters and Ethernet rate counters are read, and QSFP DOM
  power/voltage/current/temp via `ethtool -m` / `mlxlink` when available
  (passive DACs are marked `passive_dac_or_no_dom`, which is normal, not an
  error).
- **NVMe** power state via the `nvme` CLI when present.

```bash
python3 scripts/spark_power_monitor.py --interval 1 --count 5          # table
python3 scripts/spark_power_monitor.py --format json --count 1 | jq .
```

`--count 0` (default) samples continuously; `SIGINT`/`SIGTERM` exit cleanly.
Table output marks the key rails with `*` and ends with sanity checks —
`dc_input >= sys_total >= soc_pkg` should always hold.

## Components

| File | Purpose | Runs on |
|---|---|---|
| `aggregate.py` | Head-node aggregator: node discovery, SSH scraping, serves dashboard + JSON API | Head node |
| `collector.py` | Metric collection logic. Runs in-process on the head and is piped over SSH (`python3 - < collector.py`) as the remote probe — one source of truth for both paths | Head (and transiently on workers) |
| `history.py` | Long-term metric log: raw samples (1h) + 1-minute min/avg/max rollups (90 days) in a local SQLite file | Head node |
| `scripts/spark_power_monitor.py` | Standalone full-system power telemetry — reads the SPBM board controller's hwmon rails (`dc_input`, `sys_total`, `soc_pkg`, …) without `nvidia-smi`, plus ConnectX-7 link/transceiver DOM and NVMe power state | Any node, ad hoc |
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
  cluster. To publish externally, route `/` and `/api` (or `/status` and
  `/api`) to the aggregator — no nginx needed.

To add a node: get SSH working from the head to it, then either let
auto-discovery find it or add one line to `nodes.txt` and run
`sudo ./install.sh --head` again. Refresh the browser to see it.

## Reference deployment

A 4-node DGX Spark cluster running GLM-5.3-Flash on a switchless ring
(vLLM TP=RING4):

- **spark-3** — head (rank 0), serves the OpenAI-compatible API on **:8002**
- **spark-1** — dashboard host; **spark-2, spark-4** — ring workers

Deployed on spark-1 with:

```bash
sudo API_PORT=8002 ./install.sh --head
```

- The aggregator runs as systemd `cluster-status-aggregator.service` as the
  `localadmin` user (it must be the user whose SSH keys reach the workers) and
  binds `127.0.0.1:8080`. Workers are reached over their direct LAN IPs,
  pinned in `~/.ssh/config` on spark-1 — the tailnet path would work too, but
  Tailscale SSH requires an interactive browser check, which breaks
  non-interactive scraping.
- The node list is pinned in `/opt/cluster-status/nodes.txt` (spark-1 …
  spark-4); the head is detected automatically by probing `:8002` on every
  node and sorted first on the dashboard.
- `VLLM_API_KEY` lives in `/etc/cluster-status/collector.env` (chmod 600) on
  spark-1; the aggregator loads it via `EnvironmentFile` and forwards it to
  the remote probes so `/v1/models` returns the served model id. Workers need
  no key — they are classified via the vLLM GPU compute process.
- Public surface: a single Tailscale funnel mount on spark-1, `/status` →
  `http://127.0.0.1:8080/` — nothing else is exposed to the internet (see the
  Quick start for the exact command).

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

### Deploy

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

To add a node: run `install.sh` on it (bind to its tailnet IP), then add a
matching `location /api/<node>` block to the nginx router on the dashboard
host and list the node in its cluster in `config.js`. To add a whole new
cluster, append another entry to the `clusters` list in the same file — no
code changes needed.

## API

The aggregator answers:

| Endpoint | Returns |
|---|---|
| `GET /` | the dashboard |
| `GET /config.js` | dashboard config generated from discovery |
| `GET /api/nodes` | `{"cluster": ..., "nodes": {name: doc}}` for the whole cluster |
| `GET /api/<node>` | one node's status doc (502 with an error doc if the node is unreachable) |
| `GET /api/history` | long-range series: `?metric=<key>&node=<name>&hours=<H>` |

`/api/history` serves the logged history for one metric (`gpu`, `cpu`, `mem`,
`temp`, `power`, `power_total`, `model`, `uptime`) as `{"metric", "hours",
"step_s", "nodes": {name: {ts: [], lo: [], avg: [], hi: []}}}`. `power` is the
nvidia-smi GPU-only draw; `power_total` is the SPBM board controller's
full-DC-input (`dc_input`, falling back to `sys_total`) and is only present
when the `dgx_spbm_power`/`spbm` hwmon driver is loaded. Windows inside the raw hour come
from the raw samples (step 1s); anything longer from the 1-minute rollups,
downsampled server-side to ≤800 buckets so a 90-day request stays small.
`node` is optional and filters to a single node.

Each node doc has the same shape whether collected in-process or over SSH:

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

`model.role` is `"api"` when that node's inference API answers on `API_PORT`
(head) and `"worker"` when only a vLLM/SGLang compute process is detected.
`cpu_core_utils` is the per-core CPU utilization (%) measured over a short
`/proc/stat` delta (one entry per logical core); the dashboard renders it as
the CPU heatmap.

## Dashboard behavior

- Datapoints refresh every **1 s** (like `nvtop`'s default update
  interval); the trend chart keeps ~5 minutes of rolling history
  (301 points). It shows GPU utilization over the last 2 minutes by
  default; clicking the **Temp / Power / Uptime** chip on any node card
  switches the chart to that metric over the last 5 minutes (click the
  active chip again to return to GPU). Replies are served from a cached
  snapshot that is rebuilt in the background once per second, so the
  dashboard stays fast while fresh metrics are collected.
- **Long-range history** — range chips on the trend chart (Live / 1h /
  24h / 7d / 30d / 90d) switch the chart from the live in-memory window to
  the aggregator's logged history (`/api/history`). History covers GPU /
  CPU / memory utilization, temperature and power for every node; the
  series re-fetches once a minute while a range is selected. Uptime and
  model health have no long-range chart, so picking a range while one of
  them is active snaps the metric back to GPU utilization.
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

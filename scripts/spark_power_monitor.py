#!/usr/bin/env python3
"""Full-system power telemetry for DGX Spark (GB10) — no nvidia-smi.

Reads the board's power rails straight from sysfs so telemetry keeps working
even when nvidia-smi is wedged, missing, or busy, and so it can see the
subsystem rails nvidia-smi does not expose (ConnectX-7, NVMe, fans, SoC).

What it collects:

  1. SPBM board controller via hwmon — the dgx_spbm_power / spbm* kernel
     driver exposes per-rail power (uW), energy (mJ) and limit (pl1/pl2)
     readings. hwmonN instances are resolved dynamically by matching the
     `name` attribute — never hardcoded, the numbering can change on boot.
     The interesting rails: dc_input (full DC input), sys_total (whole board
     incl. ConnectX-7 / NVMe / fans), soc_pkg, cpu_gpu, gpu, dla, cpu_p/e,
     vcore, prereg and the pl1/pl2/syspl1/syspl2 limits.
  2. Interval average power from energy-counter deltas over --interval
     seconds — exact, independent of instantaneous sampling noise. 32-bit
     unsigned counter wraparound is handled (delta += 2**32 when now < prev).
  3. Every other hwmon device and /sys/class/power_supply/* — NVMe and board
     sensors often expose extra voltage/current/power rails worth watching.
  4. ConnectX-7 NICs: link state/speed, RDMA + Ethernet byte/packet counters,
     and QSFP DOM (transceiver) power/voltage/current/temp via `ethtool -m`
     / `mlxlink` when available. Passive DAC cables report no DOM power and
     are marked passive_dac_or_no_dom rather than treated as an error.
  5. NVMe power state via the `nvme` CLI when present.

Sanity checking: dc_input >= sys_total >= soc_pkg should always hold; the
table format flags violations, and energy-derived watts are cross-checked
against the instantaneous power*_input readings (hwmon's energy*_input is
formally microjoules — if the driver reports mJ, as the SPBM one is
assumed to here, a mismatch by ~1000x shows up as a UNIT warning instead
of silently wrong numbers).

Stdlib only. Import is side-effect free; the __main__ block drives sampling.

Usage:
  spark_power_monitor.py [--interval SEC] [--count N] [--format table|json]

Exit codes: 0 clean, 1 nothing found / unusable.
"""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time

SYSFS = "/sys"
HWMON = os.path.join(SYSFS, "class", "hwmon")

# hwmon name fragments identifying the DGX Spark board power controller.
SPBM_PATTERNS = ("dgx_spbm_power", "spbm")

# Rails the README/dashboard cares about, highlighted in table output.
KEY_RAILS = ("dc_input", "sys_total", "soc_pkg", "cpu_gpu", "gpu", "dla",
             "cpu_p", "cpu_e", "vcore", "prereg",
             "pl1", "pl2", "syspl1", "syspl2")

_stop = False


def _on_signal(signum, _frame):
    # SIGINT/SIGTERM: finish the current sample, then exit cleanly instead
    # of dumping a traceback (matters when run under systemd or nohup).
    global _stop
    _stop = True


def read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def read_float(path):
    v = read_text(path)
    if v is None:
        return None
    try:
        return float(v)
    except ValueError:
        return None


# --------------------------------------------------------------------------
# hwmon discovery + rail reading
# --------------------------------------------------------------------------

def hwmon_name(hwdir):
    return (read_text(os.path.join(hwdir, "name")) or "").lower()


def is_spbm(name):
    return any(p in name for p in SPBM_PATTERNS)


def discover_hwmons():
    """All hwmon dirs as (path, name), robust to missing/unreadable entries."""
    out = []
    try:
        entries = sorted(os.listdir(HWMON))
    except OSError:
        return out
    for h in entries:
        d = os.path.join(HWMON, h)
        out.append((d, hwmon_name(d)))
    return out


def spbm_hwmons():
    """The SPBM board controller's hwmon dir(s), found by name, never hwmonN."""
    return [(d, n) for d, n in discover_hwmons() if is_spbm(n)]


def _grouped_files(hwdir, prefix):
    """channel number -> {suffix: value} for <prefix><N><suffix> files."""
    groups = {}
    try:
        names = sorted(os.listdir(hwdir))
    except OSError:
        return groups
    for f in names:
        m = re.match(rf"^{prefix}(\d+)(_.*)?$", f)
        if not m:
            continue
        ch = int(m.group(1))
        suffix = m.group(2) or ""
        groups.setdefault(ch, {})[suffix] = os.path.join(hwdir, f)
    return groups


def read_power_rails(hwdir):
    """power*_label/_input pairs from one hwmon dir, uW -> W.

    Returns {channel: {"label": str, "w": float|None}}.
    """
    rails = {}
    for ch, files in _grouped_files(hwdir, "power").items():
        label = read_text(files.get("_label", "")) or f"power{ch}"
        w = read_float(files.get("_input", ""))
        if w is not None:
            w = w / 1e6  # hwmon power*_input is microwatts
        rails[ch] = {"label": label, "w": w}
    return rails


def read_energy_rails(hwdir):
    """energy*_input counters, assumed millijoules (see module docstring).

    Returns {channel: {"label": str, "mj": float|None}}.
    """
    rails = {}
    for ch, files in _grouped_files(hwdir, "energy").items():
        label = read_text(files.get("_label", "")) or f"energy{ch}"
        mj = read_float(files.get("_input", ""))
        rails[ch] = {"label": label, "mj": mj}
    return rails


def read_voltage_current(hwdir):
    """Extra voltage (in*) / current (curr*) rails, V and A."""
    out = []
    for kind, scale, unit in (("in", 1e-3, "V"), ("curr", 1e-3, "A")):
        for ch, files in sorted(_grouped_files(hwdir, kind).items()):
            label = read_text(files.get("_label", "")) or f"{kind}{ch}"
            v = read_float(files.get("_input", ""))
            if v is None:
                continue
            out.append({"label": label, "value": v * scale, "unit": unit})
    return out


def read_limits(hwdir):
    """Power limit rails (pl1/pl2/...) — power*_rated / power*_max style."""
    limits = {}
    for ch, files in sorted(_grouped_files(hwdir, "power").items()):
        label = read_text(files.get("_label", "")) or f"power{ch}"
        for suffix, key in (("_rated", "rated_w"), ("_max", "max_w"),
                            ("_cap", "cap_w"), ("_max_crit", "crit_w")):
            if suffix in files:
                v = read_float(files[suffix])
                if v is not None:
                    limits.setdefault(label, {})[key] = v / 1e6
    return limits


# --------------------------------------------------------------------------
# Energy deltas -> interval average power
# --------------------------------------------------------------------------

class EnergyTracker:
    """Interval-average watts from energy*_input deltas, wraparound-safe.

    Counters may be 32-bit unsigned and wrap; a delta that goes negative is
    therefore a wrap, not a reset, so add 2**32. Counters that genuinely
    reset (module reload) produce one bogus sample — clamp it instead of
    reporting megawatts.
    """

    def __init__(self):
        self.prev = {}   # (hwdir, ch) -> mJ

    def delta_w(self, key, now_mj, interval):
        prev = self.prev.get(key)
        self.prev[key] = now_mj
        if prev is None or now_mj is None or interval <= 0:
            return None
        delta = now_mj - prev
        if now_mj < prev:            # 32-bit unsigned wraparound
            delta += 2**32
        w = delta / 1000.0 / interval   # mJ -> Wh/1000... -> W: mJ/s / 1000
        if w < 0 or w > 1e6:         # counter reset, not real power
            return None
        return round(w, 3)


# --------------------------------------------------------------------------
# power_supply + generic hwmon scan
# --------------------------------------------------------------------------

def scan_power_supply():
    """Battery/AC adapters often carry voltage/current/power rails."""
    out = []
    base = os.path.join(SYSFS, "class", "power_supply")
    try:
        supplies = sorted(os.listdir(base))
    except OSError:
        return out
    for ps in supplies:
        d = os.path.join(base, ps)
        entry = {"name": ps, "type": read_text(os.path.join(d, "type")),
                 "rails": []}
        for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            if not re.match(r"^(voltage|current|power)_\w+$", f):
                continue
            v = read_float(os.path.join(d, f))
            if v is not None:
                unit = "V" if f.startswith("voltage") else (
                    "A" if f.startswith("current") else "W")
                entry["rails"].append({"label": f, "value": v, "unit": unit})
        out.append(entry)
    return out


def scan_other_hwmons(spbm_dirs):
    """Voltage/current/power rails from every non-SPBM hwmon (NVMe, board)."""
    out = []
    for d, name in discover_hwmons():
        if d in spbm_dirs:
            continue
        rails = [dict(r, kind="power")
                 for r in read_power_rails(d).values() if r["w"] is not None]
        rails += [dict(r, kind="vc") for r in read_voltage_current(d)]
        if rails:
            out.append({"name": name or os.path.basename(d),
                        "path": os.path.basename(d), "rails": rails})
    return out


# --------------------------------------------------------------------------
# ConnectX-7 / mlx5
# --------------------------------------------------------------------------

def mlx5_netdevs():
    """Netdevs bound to the mlx5_core driver, via the driver's sysfs tree."""
    base = os.path.join(SYSFS, "bus", "pci", "drivers", "mlx5_core")
    try:
        devs = sorted(os.listdir(base))
    except OSError:
        return []
    out = []
    for dev in devs:
        netbase = os.path.join(base, dev, "net")
        try:
            ifaces = sorted(os.listdir(netbase))
        except OSError:
            continue
        for iface in ifaces:
            out.append({"iface": iface, "pci": dev})
    return out


def link_info(iface):
    d = os.path.join(SYSFS, "class", "net", iface)
    speed = read_text(os.path.join(d, "speed"))
    return {
        "operstate": read_text(os.path.join(d, "operstate")) or "unknown",
        "speed_mbps": int(speed) if speed and speed.isdigit() else None,
        "mtu": read_text(os.path.join(d, "mtu")),
    }


def _read_counters(dirpath):
    """name -> int for every file in a counters dir (values may be hex)."""
    out = {}
    try:
        names = sorted(os.listdir(dirpath))
    except OSError:
        return out
    for f in names:
        raw = read_text(os.path.join(dirpath, f))
        if raw is None:
            continue
        try:
            out[f] = int(raw, 0)
        except ValueError:
            pass
    return out


def ib_counters():
    """RDMA port counters from /sys/class/infiniband (hex, cumulative)."""
    base = os.path.join(SYSFS, "class", "infiniband")
    try:
        devs = sorted(os.listdir(base))
    except OSError:
        return {}
    out = {}
    for dev in devs:
        ports = os.path.join(base, dev, "ports")
        try:
            port_ids = sorted(os.listdir(ports))
        except OSError:
            continue
        for p in port_ids:
            c = _read_counters(os.path.join(ports, p, "counters"))
            if c:
                out[dev] = {"port": p, "counters": c}
    return out


def ib_dev_for(iface):
    """The mlx5_* IB device backing a netdev (via its PCI parent's net list)."""
    base = os.path.join(SYSFS, "class", "infiniband")
    try:
        devs = sorted(os.listdir(base))
    except OSError:
        return None
    for dev in devs:
        netbase = os.path.join(base, dev, "device", "net")
        try:
            if iface in os.listdir(netbase):
                return dev
        except OSError:
            continue
    return None


def _run(cmd, timeout=5):
    """Command output or None — absence of the tool is not an error."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _run_priv(cmd, timeout=5):
    """Run cmd, retrying via non-interactive sudo if unprivileged access
    fails (ethtool -m and nvme get-feature need root; DGX clusters typically
    run with passwordless sudo for the admin user)."""
    out = _run(cmd, timeout)
    denied = out is None or not out.strip() \
        or "not permitted" in out or "Permission denied" in out
    if not denied:
        return out
    return _run(["sudo", "-n"] + cmd, timeout)


def parse_ethtool_module_hex(out):
    """ethtool -m hexdump -> bytes (SFF-8636 style, address-ordered).

    ethtool versions differ: some prefix every row with an explicit offset
    ("0x0040:"), older ones print bare sequential rows under a column-header
    line. Both are handled — an explicit offset is honored, otherwise rows
    fill sequentially at 16 bytes per line.
    """
    data = bytearray(256)
    running = None   # address of the next offset-less row
    for line in out.splitlines():
        m = re.match(r"\s*(?:0x)?([0-9a-fA-F]{2,6})\s*:", line)
        if m:
            base = int(m.group(1), 16)
            body = line[m.end():]
        else:
            if running is None:
                continue   # header line before the first data row
            base = running
            body = line
        words = re.findall(r"\b[0-9a-fA-F]{2}\b", body)
        # Column-header row (00 01 02 ... 0f) — not data.
        if words == [f"{i:02x}" for i in range(16)]:
            continue
        if not words:
            continue
        for i, b in enumerate(words):
            if base + i < len(data):
                data[base + i] = int(b, 16)
        running = base + 16
    return bytes(data)


# SFF-8636 / SFF-8024 identifier byte -> transceiver family.
_ID_NAMES = {
    0x03: "QSFP+ optical (SR)", 0x04: "QSFP+ optical (LR)",
    0x06: "QSFP+ optical", 0x07: "QSFP+ optical (CR?)",
    0x08: "QSFP+ active cable", 0x0c: "QSFP+ passive copper (DAC)",
    0x0d: "QSFP+ active copper", 0x11: "QSFP28 optical",
    0x12: "QSFP28 passive copper (DAC)", 0x13: "QSFP28 active copper",
}


def parse_dom(data):
    """QSFP DOM bytes -> transceiver identity + optical power readings.

    Passive DACs implement no DOM power monitors; that is normal, so the
    caller marks them passive_dac_or_no_dom instead of 'unavailable'.
    """
    ident = data[0]
    name = _ID_NAMES.get(ident)
    if name is None:
        name = "optical" if ident not in (0x0c, 0x12) else "passive copper (DAC)"
    dom = {"identifier": f"0x{ident:02x}", "type": name}
    if ident in (0x0c, 0x12):   # passive copper: no DOM power to read
        dom["status"] = "passive_dac_or_no_dom"
        return dom
    # SFF-8636: temp (byte 22-23, 1/256 C), Vcc (26-27, 0.1 mV),
    # TX bias (126-133), TX power (138-145), RX power (146-153) —
    # per-lane 2-byte big-endian, power in 0.1 uW.
    temp_raw = (data[22] << 8) | data[23]
    vcc_raw = (data[26] << 8) | data[27]
    tx = [((data[138 + 2 * i] << 8) | data[139 + 2 * i]) * 0.1 / 1e6
          for i in range(4)]
    rx = [((data[146 + 2 * i] << 8) | data[147 + 2 * i]) * 0.1 / 1e6
          for i in range(4)]
    if temp_raw:
        dom["temp_c"] = round(temp_raw / 256.0, 1)
    if vcc_raw:
        dom["vcc_v"] = round(vcc_raw * 0.1 / 1e3, 3)
    if any(tx):
        dom["tx_power_w"] = [round(x, 6) for x in tx]
    if any(rx):
        dom["rx_power_w"] = [round(x, 6) for x in rx]
    dom["status"] = "dom" if (temp_raw or any(tx) or any(rx)) \
        else "passive_dac_or_no_dom"
    return dom


def parse_mlxlink(out):
    """mlxlink output -> {"tx_power_mw": [...], "rx_power_mw": [...], ...}."""
    dom = {}
    for key in ("Temperature", "Voltage", "RX Power", "TX Power"):
        m = re.search(rf"{key}.*?:\s*(.+)", out)
        if m:
            dom[key.lower().replace(" ", "_")] = m.group(1).strip()
    return dom


def query_dom(iface):
    """Best-effort transceiver telemetry for one netdev."""
    hexout = _run_priv(["ethtool", "-m", iface, "hex", "on"])
    if hexout:
        data = parse_ethtool_module_hex(hexout)
        if any(data):
            return parse_dom(data)
    plain = _run_priv(["ethtool", "-m", iface])
    if plain and re.search(r"\bIdentifier\b", plain):
        m = re.search(r"Identifier\s*:\s*(0x[0-9a-fA-F]+|\d+)", plain)
        ident = int(m.group(1), 0) if m else None
        return {"identifier": f"0x{ident:02x}" if ident is not None else "?",
                "type": _ID_NAMES.get(ident, "unknown"),
                "status": "plain-output-no-dom"}
    mlx = _run(["mlxlink", "-m", iface]) if _run(["which", "mlxlink"]) else None
    if mlx:
        d = parse_mlxlink(mlx)
        if d:
            d["status"] = "mlxlink"
            return d
    return {"status": "passive_dac_or_no_dom",
            "note": "no ethtool/mlxlink DOM data"}


def connectx_snapshot(prev_counters=None, interval=1.0):
    """Link state, DOM and counter deltas for every mlx5 netdev."""
    out = []
    ib = ib_counters()
    for dev in mlx5_netdevs():
        iface = dev["iface"]
        entry = {"iface": iface, "pci": dev["pci"], **link_info(iface)}
        ibdev = ib_dev_for(iface)
        entry["ibdev"] = ibdev
        # Ethernet byte/packet deltas from /sys/class/net — the cumulative
        # counters themselves are meaningless, only the rate matters.
        d = os.path.join(SYSFS, "class", "net", iface, "statistics")
        stats = _read_counters(d)
        if prev_counters and interval > 0:
            prev = prev_counters.get(iface, {})
            rates = {}
            for k in ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets"):
                if k in stats and k in prev:
                    delta = stats[k] - prev[k]
                    if delta < 0:            # 32-bit counter wrap
                        delta += 2**32
                    rates[k + "_ps"] = round(delta / interval, 1)
            entry["rates"] = rates
        entry["eth_counters"] = stats
        if ibdev and ibdev in ib:
            entry["rdma_counters"] = ib[ibdev]["counters"]
        entry["dom"] = query_dom(iface)
        out.append(entry)
    return out


def nvme_power_state():
    """NVMe power management state via the nvme CLI, or sysfs fallback."""
    out = []
    try:
        nvmes = sorted(os.listdir(os.path.join(SYSFS, "class", "nvme")))
    except OSError:
        return out
    for nv in nvmes:
        entry = {"device": f"/dev/{nv}",
                 "model": read_text(os.path.join(
                     SYSFS, "class", "nvme", nv, "model")),
                 "state": read_text(os.path.join(
                     SYSFS, "class", "nvme", nv, "power", "runtime_status"))}
        block = os.path.join(SYSFS, "class", "nvme", nv)
        try:
            ns = sorted(x for x in os.listdir(block) if x.startswith(nv + "n"))
        except OSError:
            ns = []
        dev = f"/dev/{ns[0]}" if ns else f"/dev/{nv}"
        feat = _run_priv(["nvme", "get-feature", dev, "-f", "0x02", "-H"])
        if feat:
            # Line looks like: "Power State   (PS): 4" — allow the
            # parenthesized short name between the label and the colon.
            m = re.search(r"[Pp]ower\s+[Ss]tate[^:\n]*:\s*(\S+)", feat)
            if m:
                entry["power_state"] = m.group(1)
                entry["feature_raw"] = feat.strip().splitlines()[0]
        out.append(entry)
    return out


# --------------------------------------------------------------------------
# Sampling + output
# --------------------------------------------------------------------------

def sample(tracker, prev_eth, interval):
    """One full telemetry pass."""
    spbm = spbm_hwmons()
    spbm_data = []
    for d, name in spbm:
        powers = read_power_rails(d)
        energies = read_energy_rails(d)
        rails = []
        for ch, p in sorted(powers.items()):
            e = energies.get(ch)
            w = p["w"]
            ew = tracker.delta_w((d, ch), e["mj"], interval) if e else None
            rails.append({"label": p["label"], "w": w, "energy_w": ew,
                          "energy_mj": e["mj"] if e else None,
                          "key": p["label"] in KEY_RAILS})
        for ch, e in sorted(energies.items()):
            if ch in powers:
                continue   # already paired with a power rail above
            rails.append({"label": e["label"], "w": None,
                          "energy_w": tracker.delta_w((d, ch), e["mj"],
                                                      interval),
                          "energy_mj": e["mj"], "key": e["label"] in KEY_RAILS})
        spbm_data.append({"hwmon": os.path.basename(d), "name": name,
                          "rails": rails,
                          "limits": read_limits(d),
                          "voltage_current": read_voltage_current(d)})
    eth = {}
    cx = connectx_snapshot(prev_eth, interval)
    for dev in cx:
        eth[dev["iface"]] = _read_counters(os.path.join(
            SYSFS, "class", "net", dev["iface"], "statistics"))
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(interval, 3),
        "spbm": spbm_data,
        "spbm_found": bool(spbm),
        "power_supply": scan_power_supply(),
        "other_hwmons": scan_other_hwmons({d for d, _ in spbm}),
        "connectx": cx,
        "nvme": nvme_power_state(),
        "_eth_raw": eth,          # carried between samples, stripped on output
    }


def sanity_check(sample_doc):
    """dc_input >= sys_total >= soc_pkg should hold; flag violations."""
    checks = []
    spbm = sample_doc["spbm"]
    if not spbm:
        checks.append({"check": "spbm_present", "ok": False,
                       "detail": "no dgx_spbm_power/spbm* hwmon found"})
        return checks
    for s in spbm:
        w = {r["label"]: r["w"] for r in s["rails"] if r["w"] is not None}
        pairs = [("dc_input", "sys_total"), ("sys_total", "soc_pkg")]
        for hi, lo in pairs:
            if hi in w and lo in w:
                ok = w[hi] >= w[lo] - 0.25   # 0.25 W tolerance for sampling skew
                checks.append({
                    "check": f"{hi} >= {lo}",
                    "ok": ok,
                    "detail": f"{w[hi]:.2f} W vs {w[lo]:.2f} W",
                })
        # Unit cross-check: energy-derived watts vs instantaneous watts.
        for r in s["rails"]:
            if r["w"] and r["energy_w"] and r["w"] > 1.0:
                ratio = r["energy_w"] / r["w"]
                if not 0.1 < ratio < 10.0:
                    checks.append({
                        "check": f"energy_unit({r['label']})",
                        "ok": False,
                        "detail": f"energy-delta {r['energy_w']:.2f} W vs "
                                  f"instantaneous {r['w']:.2f} W "
                                  f"({ratio:.0f}x — energy*_input unit may be "
                                  f"uJ, not mJ)",
                    })
    return checks


def _strip(doc):
    return {k: v for k, v in doc.items() if not k.startswith("_")}


def format_table(doc, checks):
    lines = []
    lines.append(f"timestamp: {doc['ts']}   interval: {doc['elapsed_s']}s")
    if not doc["spbm_found"]:
        lines.append("")
        lines.append("!! no dgx_spbm_power / spbm* hwmon device found")
        lines.append("   (kernel driver not loaded? check: lsmod | grep -i spbm,")
        lines.append("    /sys/bus/acpi/devices/ for NVDA8800, secure boot state)")
    for s in doc["spbm"]:
        lines.append("")
        lines.append(f"== SPBM board power ({s['hwmon']}, name={s['name']}) ==")
        lines.append(f"{'rail':<12}{'now W':>10}{'avg W':>10}")
        for r in s["rails"]:
            mark = "*" if r["key"] else " "
            now = f"{r['w']:.2f}" if r["w"] is not None else "—"
            avg = f"{r['energy_w']:.2f}" if r["energy_w"] is not None else "—"
            lines.append(f"{mark}{r['label']:<11}{now:>10}{avg:>10}")
        if s["limits"]:
            lines.append("  limits: " + json.dumps(s["limits"]))
        if s["voltage_current"]:
            vc = ", ".join(f"{r['label']}={r['value']:.2f}{r['unit']}"
                           for r in s["voltage_current"])
            lines.append(f"  v/i rails: {vc}")
    lines.append("")
    lines.append("== power_supply ==")
    for ps in doc["power_supply"] or []:
        rs = ", ".join(f"{r['label']}={r['value']:.2f}{r['unit']}"
                       for r in ps["rails"]) or "no rails"
        lines.append(f"  {ps['name']} ({ps['type']}): {rs}")
    if not doc["power_supply"]:
        lines.append("  (none)")
    lines.append("")
    lines.append("== other hwmon devices ==")
    for h in doc["other_hwmons"] or []:
        rs = ", ".join(f"{r['label']}={r['value']:.2f}{r['unit']}"
                       for r in h["rails"])
        lines.append(f"  {h['name']} [{h['path']}]: {rs}")
    if not doc["other_hwmons"]:
        lines.append("  (none with power/voltage/current rails)")
    lines.append("")
    lines.append("== ConnectX-7 (mlx5_core) ==")
    for c in doc["connectx"] or []:
        sp = f"{c['speed_mbps']} Mb/s" if c["speed_mbps"] else "—"
        lines.append(f"  {c['iface']} ({c['pci']}): {c['operstate']}, {sp}, "
                     f"mtu {c['mtu']}")
        dom = c["dom"]
        lines.append(f"    transceiver: {dom.get('type', '?')} "
                     f"({dom.get('status', '?')})")
        for k in ("temp_c", "vcc_v", "tx_power_w", "rx_power_w"):
            if k in dom:
                lines.append(f"    DOM {k}: {dom[k]}")
        r = c.get("rates") or {}
        if r:
            lines.append(f"    rates: rx {r.get('rx_bytes_ps', 0) / 1e6:.1f} "
                         f"MB/s, tx {r.get('tx_bytes_ps', 0) / 1e6:.1f} MB/s")
        rd = c.get("rdma_counters") or {}
        interesting = {k: rd[k] for k in sorted(rd)
                       if k in ("port_xmit_data", "port_rcv_data",
                                "port_xmit_packets", "port_rcv_packets")}
        if interesting:
            lines.append(f"    rdma: " + ", ".join(
                f"{k}={v}" for k, v in interesting.items()))
    if not doc["connectx"]:
        lines.append("  (no mlx5_core netdevs found)")
    lines.append("")
    lines.append("== NVMe ==")
    for n in doc["nvme"] or []:
        lines.append(f"  {n['device']}: model={n.get('model') or '?'} "
                     f"runtime={n.get('state') or '?'} "
                     f"power_state={n.get('power_state') or 'n/a (no nvme CLI?)'}")
    if not doc["nvme"]:
        lines.append("  (none)")
    lines.append("")
    lines.append("== sanity checks ==")
    for c in checks:
        lines.append(f"  [{'ok ' if c['ok'] else 'FAIL'}] {c['check']}: "
                     f"{c['detail']}")
    if doc.get("_unit_warning"):
        lines.append(f"  [WARN] {doc['_unit_warning']}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="DGX Spark full-system power telemetry (sysfs, no nvidia-smi)")
    ap.add_argument("--interval", type=float, default=1.0,
                    help="seconds between samples (default 1.0)")
    ap.add_argument("--count", type=int, default=0,
                    help="number of samples, 0 = continuous (default 0)")
    ap.add_argument("--format", choices=["table", "json"], default="table",
                    help="output format (default table)")
    args = ap.parse_args(argv)

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    tracker = EnergyTracker()
    prev_eth = {}
    out = sys.stdout
    n = 0
    while not _stop:
        t0 = time.time()
        doc = sample(tracker, prev_eth, args.interval)
        prev_eth = doc["_eth_raw"]
        checks = sanity_check(doc)
        doc = _strip(doc)
        if args.format == "json":
            doc["checks"] = checks
            print(json.dumps(doc), file=out)
            out.flush()
        else:
            print(format_table(doc, checks))
            if args.count == 0:
                print("\n" + "-" * 60)
            out.flush()
        n += 1
        if args.count and n >= args.count:
            break
        # Sleep the remainder of the interval, waking early on stop.
        deadline = t0 + args.interval
        while not _stop and time.time() < deadline:
            time.sleep(min(0.2, max(0.0, deadline - time.time())))

    # Nothing usable found is worth a nonzero exit for scripts/CI callers.
    if not spbm_hwmons() and not mlx5_netdevs():
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

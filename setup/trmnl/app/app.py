#!/usr/bin/env python3
"""
Homelab hardware -> TRMNL push script.

Reads node_exporter metrics from your Prometheus, builds a small JSON summary,
and POSTs it to a TRMNL private plugin webhook. Outbound HTTPS only: nothing in
your homelab has to be exposed to the internet.

Python 3.8+, standard library only. Configure with environment variables:

  PROM_URL        Prometheus base URL            (default http://localhost:9090)
  TRMNL_WEBHOOK   Private plugin webhook URL     (required unless DRY_RUN=1)
  NODE_SELECTOR   PromQL label selector for node_exporter targets
                  (default job="node"   <- GUESS: check your job name)
  MAX_NODES       Rows shown on screen           (default 6)
  MAX_ALERTS      Alerts shown on screen         (default 4)
  TZ_OFFSET_MIN   Minutes from UTC for the "updated" stamp, e.g. 60 (default: local time)
  SMART_SELECTOR  PromQL label selector for smartctl_exporter series (default: none, all disks)
  MAX_DISKS       Problem disks listed on screen (default 3)
  DRY_RUN=1       Print the payload instead of sending it

SMART rules (a disk is listed as a problem if any is true):
  overall SMART status FAILED            -> FAIL
  NVMe wear (percentage_used) >= 80%     -> WARN
  reallocated or pending sectors > 0     -> WARN
  NVMe media errors > 0                  -> WARN
  drive temperature >= 55 C              -> WARN
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

PROM = os.environ.get("PROM_URL", "http://localhost:9090").rstrip("/")
HOOK = os.environ.get("TRMNL_WEBHOOK", "https://trmnl.com/api/custom_plugins/98a72020-94eb-44de-aee1-e7af222bf26e")
SEL = os.environ.get("NODE_SELECTOR", 'job="node"')
MAX_NODES = int(os.environ.get("MAX_NODES", "6"))
MAX_ALERTS = int(os.environ.get("MAX_ALERTS", "4"))
DRY = os.environ.get("DRY_RUN") == "1"
SSEL = os.environ.get("SMART_SELECTOR", "")
MAX_DISKS = int(os.environ.get("MAX_DISKS", "3"))
FS = 'fstype!~"tmpfs|overlay|squashfs|ramfs|nsfs|devtmpfs"'

QUERIES = {
    "up": f"up{{{SEL}}}",
    "cpu": f'100 * (1 - avg by (instance) (rate(node_cpu_seconds_total{{{SEL},mode="idle"}}[5m])))',
    "mem": f"100 * (1 - node_memory_MemAvailable_bytes{{{SEL}}} / node_memory_MemTotal_bytes{{{SEL}}})",
    # Fullest real filesystem on each host
    "dsk": f"max by (instance) (100 * (1 - node_filesystem_avail_bytes{{{SEL},{FS}}} / node_filesystem_size_bytes{{{SEL},{FS}}}))",
    # Hottest sensor on each host (needs the hwmon collector; VMs usually report nothing)
    "tmp": f"max by (instance) (node_hwmon_temp_celsius{{{SEL}}})",
    "upd": f"(time() - node_boot_time_seconds{{{SEL}}}) / 86400",
    "name": f"node_uname_info{{{SEL}}}",
}


def prom(q):
    url = f"{PROM}/api/v1/query?" + urllib.parse.urlencode({"query": q})
    with urllib.request.urlopen(url, timeout=15) as r:
        body = json.load(r)
    if body.get("status") != "success":
        raise RuntimeError(f"Prometheus error for {q}: {body}")
    return body["data"]["result"]


def by_instance(q):
    out = {}
    for s in prom(q):
        try:
            out[s["metric"].get("instance", "?")] = float(s["value"][1])
        except (ValueError, KeyError):
            pass
    return out


def by_disk(q):
    out = {}
    for s in prom(q):
        m = s["metric"]
        try:
            out[(m.get("instance", "?"), m.get("device", "?"))] = float(s["value"][1])
        except ValueError:
            pass
    return out


def smart():
    """Disk health from smartctl_exporter. Returns None if it isn't scraped."""
    sel = f"{SSEL}," if SSEL else ""
    attr = lambda name: by_disk(f'smartctl_device_attribute{{{sel}attribute_name="{name}",attribute_value_type="raw"}}')
    status = by_disk(f"smartctl_device_smart_status{{{SSEL}}}")
    if not status:
        return None
    wear = by_disk(f"smartctl_device_percentage_used{{{SSEL}}}")
    media = by_disk(f"smartctl_device_media_errors{{{SSEL}}}")
    temp = by_disk(f'smartctl_device_temperature{{{sel}temperature_type="current"}}')
    realloc, pending = attr("Reallocated_Sector_Ct"), attr("Current_Pending_Sector")

    bad = []
    for key, ok in status.items():
        why = []
        if ok == 0:
            why.append("SMART FAILED")
        if wear.get(key, 0) >= 80:
            why.append(f"wear {wear[key]:.0f}%")
        if realloc.get(key, 0) > 0:
            why.append(f"{realloc[key]:.0f} realloc")
        if pending.get(key, 0) > 0:
            why.append(f"{pending[key]:.0f} pending")
        if media.get(key, 0) > 0:
            why.append(f"{media[key]:.0f} media err")
        if temp.get(key, 0) >= 55:
            why.append(f"{temp[key]:.0f}°")
        if why:
            bad.append({"h": short(key[0])[:12], "d": key[1].replace("/dev/", "")[:10],
                        "w": " · ".join(why)[:40], "f": int(ok == 0)})
    bad.sort(key=lambda d: -d["f"])
    return {
        "ok": len(status) - len(bad), "tot": len(status),
        "bad": bad[:MAX_DISKS], "more": max(0, len(bad) - MAX_DISKS),
        "tmax": round(max(temp.values(), default=0)),
        "wmax": round(max(wear.values(), default=0)),
    }


HOSTNAMES = {}  # "10.0.0.3" -> "nas", filled from node_uname_info


def short(instance):
    """Readable host name for any exporter's instance label (port stripped, IPs mapped to nodename)."""
    host = instance.rsplit(":", 1)[0] if instance.count(":") == 1 else instance
    if host in HOSTNAMES:
        return HOSTNAMES[host]
    return host if host.replace(".", "").isdigit() else host.split(".")[0]


def collect():
    data = {k: by_instance(v) for k, v in QUERIES.items() if k != "name"}
    names = {s["metric"].get("instance"): s["metric"].get("nodename") for s in prom(QUERIES["name"])}
    for inst, nodename in names.items():
        if inst and nodename:
            HOSTNAMES[inst.rsplit(":", 1)[0]] = nodename

    nodes = []
    for inst, up in data["up"].items():
        n = {"n": (names.get(inst) or short(inst))[:14], "up": int(up)}
        for k in ("cpu", "mem", "dsk", "tmp", "upd"):
            if inst in data[k]:
                n[k] = round(data[k][inst])
        nodes.append(n)
    # Down hosts first, then busiest
    nodes.sort(key=lambda n: (n["up"], -max(n.get("cpu", 0), n.get("mem", 0), n.get("dsk", 0))))

    alerts = []
    for s in prom('ALERTS{alertstate="firing"}'):
        m = s["metric"]
        sev = m.get("severity", "warning").lower()
        alerts.append({
            "s": "crit" if sev in ("critical", "page", "error") else "warn",
            "a": m.get("alertname", "?")[:32],
            "i": short(m.get("instance", m.get("pod", m.get("namespace", ""))))[:18],
        })
    alerts.sort(key=lambda a: a["s"] != "crit")

    try:
        sm = smart()
    except Exception:  # SMART is optional; never block the rest of the screen
        sm = None

    off = os.environ.get("TZ_OFFSET_MIN")
    now = datetime.now(timezone(timedelta(minutes=int(off)))) if off else datetime.now()
    return {
        "ts": now.strftime("%H:%M"),
        "nup": sum(n["up"] for n in nodes),
        "ntot": len(nodes),
        "crit": sum(a["s"] == "crit" for a in alerts),
        "warn": sum(a["s"] == "warn" for a in alerts),
        "al": alerts[:MAX_ALERTS],
        "more": max(0, len(alerts) - MAX_ALERTS),
        "nodes": nodes[:MAX_NODES],
        **({"sm": sm} if sm else {}),
    }


def push(payload):
    body = json.dumps({"merge_variables": payload}, separators=(",", ":")).encode()
    if len(body) > 2000:
        print(f"warning: payload is {len(body)} bytes; TRMNL's free webhook limit is about 2 KB", file=sys.stderr)
    # TRMNL sits behind Cloudflare, which answers 403 to Python's default
    # "Python-urllib/3.x" User-Agent, so send a normal one.
    req = urllib.request.Request(HOOK, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; homelab-trmnl-push/1.1)",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            print(f"pushed {len(body)} bytes, HTTP {r.status}")
    except urllib.error.HTTPError as e:
        detail = e.read(300).decode("utf-8", "replace")
        sys.exit(f"TRMNL rejected the push: HTTP {e.code} {e.reason}\n{detail}")


def main():
    try:
        payload = collect()
    except Exception as e:  # Prometheus unreachable: still tell the screen
        payload = {"ts": time.strftime("%H:%M"), "err": str(e)[:120], "nodes": [], "al": []}
    if DRY or not HOOK:
        print(json.dumps(payload, indent=2))
        if not HOOK and not DRY:
            sys.exit("TRMNL_WEBHOOK is not set (printed payload above)")
        return
    push(payload)


if __name__ == "__main__":
    main()
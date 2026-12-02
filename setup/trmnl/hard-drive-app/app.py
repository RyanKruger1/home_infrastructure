#!/usr/bin/env python3
"""
Homelab hardware -> TRMNL push script (hardware screen + optional Drives screen).

Reads node_exporter metrics from your Prometheus, builds a small JSON summary,
and POSTs it to a TRMNL private plugin webhook. Outbound HTTPS only: nothing in
your homelab has to be exposed to the internet.

Python 3.8+, standard library only. Configure with environment variables:

  PROM_URL        Prometheus base URL            (default http://localhost:9090)
  TRMNL_WEBHOOK   Private plugin webhook URL     (required unless DRY_RUN=1)
  NODE_SELECTOR   PromQL label selector for node_exporter targets
                  (default: auto-detect every job that exports node_boot_time_seconds)
  MAX_NODES       Rows shown on screen           (default 6)
  MAX_ALERTS      Alerts shown on screen         (default 4)
  TZ_OFFSET_MIN   Minutes from UTC for the "updated" stamp, e.g. 60 (default: local time)
  SMART_SELECTOR  PromQL label selector for smartctl_exporter series (default: none, all disks)
  MAX_DISKS       Problem disks listed on the hardware screen (default 3)
  TRMNL_DRIVES_WEBHOOK  Optional second private plugin for the per-drive "Drives" screen
  MAX_DRIVE_ROWS  Drives listed on the Drives screen (default 9)
  CARD_MAX        Up to this many drives, the Drives screen shows a detail card per drive (default 4)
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
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

PROM = os.environ.get("PROM_URL", "http://prometheus-server.monitoring.svc.cluster.local").rstrip("/")
HOOK = os.environ.get("TRMNL_WEBHOOK", "https://trmnl.com/api/custom_plugins/282c3c99-5399-4889-bfaa-04e69e15347a")
SEL_ENV = os.environ.get("NODE_SELECTOR", "").strip()
MAX_NODES = int(os.environ.get("MAX_NODES", "6"))
MAX_ALERTS = int(os.environ.get("MAX_ALERTS", "4"))
DRY = os.environ.get("DRY_RUN") == "1"
SSEL = os.environ.get("SMART_SELECTOR", "")
MAX_DISKS = int(os.environ.get("MAX_DISKS", "3"))
DRIVES_HOOK = os.environ.get("TRMNL_DRIVES_WEBHOOK", "")
MAX_DRIVE_ROWS = int(os.environ.get("MAX_DRIVE_ROWS", "9"))
CARD_MAX = int(os.environ.get("CARD_MAX", "4"))
FS = 'fstype!~"tmpfs|overlay|squashfs|ramfs|nsfs|devtmpfs"'

def queries(SEL):
    return {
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


def drives():
    """Per-drive SMART details from smartctl_exporter. Returns [] if it isn't scraped."""
    sel = f"{SSEL}," if SSEL else ""
    attr = lambda name: by_disk(f'smartctl_device_attribute{{{sel}attribute_name="{name}",attribute_value_type="raw"}}')
    status = by_disk(f"smartctl_device_smart_status{{{SSEL}}}")
    if not status:
        return []
    wear = by_disk(f"smartctl_device_percentage_used{{{SSEL}}}")
    media = by_disk(f"smartctl_device_media_errors{{{SSEL}}}")
    temp = by_disk(f'smartctl_device_temperature{{{sel}temperature_type="current"}}')
    hours = by_disk(f"smartctl_device_power_on_seconds{{{SSEL}}}")
    cap = by_disk(f"smartctl_device_capacity_bytes{{{SSEL}}}")
    realloc, pending = attr("Reallocated_Sector_Ct"), attr("Current_Pending_Sector")
    info = {(m["metric"].get("instance", "?"), m["metric"].get("device", "?")): m["metric"]
            for m in prom(f"smartctl_device{{{SSEL}}}")}
    models = {k: v.get("model_name", "") for k, v in info.items()}
    uncorr, crc, lbas = attr("Offline_Uncorrectable"), attr("UDMA_CRC_Error_Count"), attr("Total_LBAs_Written")
    detail = len(status) <= CARD_MAX  # few drives: send full per-drive detail for the card layout
    if detail:
        cycles = by_disk(f"smartctl_device_power_cycle_count{{{SSEL}}}")
        written = by_disk(f"smartctl_device_bytes_written{{{SSEL}}}")
        spare = by_disk(f"smartctl_device_available_spare{{{SSEL}}}")
        errlog = by_disk(f"smartctl_device_num_err_log_entries{{{SSEL}}}")

    out = []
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
        if uncorr.get(key, 0) > 0:
            why.append(f"{uncorr[key]:.0f} uncorrectable")
        if media.get(key, 0) > 0:
            why.append(f"{media[key]:.0f} media err")
        if temp.get(key, 0) >= 55:
            why.append(f"{temp[key]:.0f}°")
        d = {"h": short(key[0])[:12], "d": key[1].replace("/dev/", "")[:10],
             "m": models.get(key, "")[:30], "s": 2 if ok == 0 else (1 if why else 0)}
        if why:
            d["x"] = " · ".join(why)[:40]
        if key in cap:
            tb = cap[key] / 1e12
            d["c"] = f"{tb:.0f}T" if tb >= 9.5 else (f"{tb:.1f}T" if tb >= 1 else f"{cap[key] / 1e9:.0f}G")
        if key in temp:
            d["t"] = round(temp[key])
        if key in hours:
            d["a"] = round(hours[key] / 31_557_600, 1)  # years powered on
        if key in wear:
            d["w"] = round(wear[key])
        sectors = realloc.get(key, 0) + pending.get(key, 0) + uncorr.get(key, 0) + media.get(key, 0)
        if key in realloc or key in pending or key in media:
            d["b"] = round(sectors)
        if detail:
            d["i"] = info.get(key, {}).get("interface", "")[:6]
            kv = []  # [label, value, highlight]
            add = lambda label, val, hot=0: kv.append([label, val, int(bool(hot))])
            if key in temp:
                add("Temperature", f"{temp[key]:.0f}°C", temp[key] >= 55)
            if key in hours:
                h = hours[key] / 3600
                add("Powered on", f"{h:,.0f} h")
            if key in cycles:
                add("Power cycles", f"{cycles[key]:,.0f}")
            tbw = written.get(key, lbas.get(key, 0) * 512 if key in lbas else None)
            if tbw is not None:
                add("Written", f"{tbw / 1e12:,.1f} TB")
            if key in wear:
                add("Wear used", f"{wear[key]:.0f}%", wear[key] >= 80)
            if key in spare:
                add("Spare left", f"{spare[key]:.0f}%", spare[key] <= 20)
            if key in realloc:
                add("Reallocated", f"{realloc[key]:.0f}", realloc[key] > 0)
            if key in pending:
                add("Pending", f"{pending[key]:.0f}", pending[key] > 0)
            if key in uncorr:
                add("Uncorrectable", f"{uncorr[key]:.0f}", uncorr[key] > 0)
            if key in crc:
                add("CRC errors", f"{crc[key]:.0f}", crc[key] > 0)
            if key in media:
                add("Media errors", f"{media[key]:.0f}", media[key] > 0)
            if key in errlog:
                add("Error log", f"{errlog[key]:.0f}")
            d["kv"] = kv[:11]
        out.append(d)
    out.sort(key=lambda d: (-d["s"], d["h"], d["d"]))
    return out


def smart(disks):
    """Compact SMART summary for the main hardware screen."""
    if not disks:
        return None
    bad = [{"h": d["h"], "d": d["d"], "w": d.get("x", ""), "f": int(d["s"] == 2)} for d in disks if d["s"]]
    return {
        "ok": len(disks) - len(bad), "tot": len(disks),
        "bad": bad[:MAX_DISKS], "more": max(0, len(bad) - MAX_DISKS),
        "tmax": max((d.get("t", 0) for d in disks), default=0),
        "wmax": max((d.get("w", 0) for d in disks), default=0),
    }


HOSTNAMES = {}  # "10.0.0.3" -> "nas", filled from node_uname_info


def short(instance):
    """Readable host name for any exporter's instance label (port stripped, IPs mapped to nodename)."""
    host = instance.rsplit(":", 1)[0] if instance.count(":") == 1 else instance
    if host in HOSTNAMES:
        return HOSTNAMES[host]
    return host if host.replace(".", "").isdigit() else host.split(".")[0]


def node_selector():
    """Use NODE_SELECTOR if it matches something; otherwise find node_exporter's job name(s) automatically."""
    if SEL_ENV and prom(f"node_boot_time_seconds{{{SEL_ENV}}}"):
        return SEL_ENV
    jobs = sorted({s["metric"].get("job", "") for s in prom("node_boot_time_seconds")} - {""})
    sel = f'job=~"{"|".join(jobs)}"' if jobs else 'job="node"'
    note = f"NODE_SELECTOR {SEL_ENV!r} matched nothing; " if SEL_ENV else ""
    print(f"{note}using auto-detected {sel}", file=sys.stderr)
    return sel


def collect():
    QUERIES = queries(node_selector())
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
        disks = drives()
    except Exception:  # SMART is optional; never block the rest of the screen
        disks = []
    sm = smart(disks)

    main = {
        "ts": stamp(),
        "nup": sum(n["up"] for n in nodes),
        "ntot": len(nodes),
        "crit": sum(a["s"] == "crit" for a in alerts),
        "warn": sum(a["s"] == "warn" for a in alerts),
        "al": alerts[:MAX_ALERTS],
        "more": max(0, len(alerts) - MAX_ALERTS),
        "nodes": nodes[:MAX_NODES],
        **({"sm": sm} if sm else {}),
    }
    drive_screen = {
        "ts": main["ts"],
        "n": len(disks),
        "ok": sum(d["s"] == 0 for d in disks),
        "warn": sum(d["s"] == 1 for d in disks),
        "fail": sum(d["s"] == 2 for d in disks),
        "tmax": sm["tmax"] if sm else 0,
        "card": int(0 < len(disks) <= CARD_MAX),
        "dr": disks[:MAX_DRIVE_ROWS],
        "more": max(0, len(disks) - MAX_DRIVE_ROWS),
    }
    return main, drive_screen


def stamp():
    off = os.environ.get("TZ_OFFSET_MIN")
    now = datetime.now(timezone(timedelta(minutes=int(off)))) if off else datetime.now()
    return now.strftime("%H:%M")


def push(payload, hook):
    body = json.dumps({"merge_variables": payload}, separators=(",", ":")).encode()
    if len(body) > 2000:
        print(f"warning: payload is {len(body)} bytes; TRMNL's free webhook limit is about 2 KB", file=sys.stderr)
    # TRMNL sits behind Cloudflare, which answers 403 to Python's default
    # "Python-urllib/3.x" User-Agent, so send a normal one.
    req = urllib.request.Request(hook, data=body, method="POST", headers={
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
        payload, drive_screen = collect()
        print(json.dumps({"hardware": payload, "drives": drive_screen}, indent=2))
    except Exception as e:  # Prometheus unreachable: still tell the screens
        err = {"ts": stamp(), "err": str(e)[:120]}
        payload, drive_screen = {**err, "nodes": [], "al": []}, {**err, "dr": []}
    if DRY or not HOOK:
        print(json.dumps({"hardware": payload, "drives": drive_screen}, indent=2))
        if not HOOK and not DRY:
            sys.exit("TRMNL_WEBHOOK is not set (printed payload above)")
        return
    push(payload, HOOK)
    if DRIVES_HOOK:
        push(drive_screen, DRIVES_HOOK)


if __name__ == "__main__":
    main()
import json
import os
import urllib.parse
import urllib.request
import datetime

# Where Prometheus runs. Change this to your Prometheus address.
PROMETHEUS = "http://prometheus-server.monitoring.svc.cluster.local"

# The webhook URL of your TRMNL private plugin, read from an environment variable
# so the secret URL is not written in the script.
TRMNL_WEBHOOK = os.environ.get("TRMNL_WEBHOOK", "https://trmnl.com/api/custom_plugins/282c3c99-5399-4889-bfaa-04e69e15347a")


def query(promql):
    """Ask Prometheus one question and return a list of (labels, value) pairs."""
    # Build the URL, e.g. http://localhost:9090/api/v1/query?query=smartctl_device_smart_status
    url = PROMETHEUS + "/api/v1/query?" + urllib.parse.urlencode({"query": promql})

    # Call Prometheus and read the JSON answer.
    with urllib.request.urlopen(url) as response:
        data = json.load(response)

    # Each result has "metric" (the labels, e.g. {"device": "sda"})
    # and "value" ([timestamp, "33"]). We keep the labels and the number.
    results = []
    for item in data["data"]["result"]:
        labels = item["metric"]
        value = float(item["value"][1])
        results.append((labels, value))
    return results


def drive_entry(drives, device):
    """Return the dict for this drive, creating an empty one the first time we see it."""
    if device not in drives:
        drives[device] = {}
    return drives[device]


# ---------------------------------------------------------------------------
# Step 1: collect the metrics, one dict per drive
# After this step `drives` looks like:
#   {"sda": {"temperature": 33, "hours": 118, "health": "PASSED"}, ...}
# ---------------------------------------------------------------------------
drives = {}

# Current temperature in °C
for labels, value in query('smartctl_device_temperature{temperature_type="current"}'):
    drive_entry(drives, labels["device"])["temperature"] = round(value)

# Power-on time. The exporter reports seconds; "/ 3600" converts to hours inside Prometheus.
for labels, value in query("smartctl_device_power_on_seconds / 3600"):
    drive_entry(drives, labels["device"])["hours"] = round(value)

#
FILESYSTEMS = {
    "sda":   "/dev/sda1",
    "sdb":   "/dev/sdb1",
    "nvme0": "/dev/mapper/ubuntu--vg-ubuntu--lv",   # root volume; nvme0n1p2 is just /boot
}

for labels, value in query("100 * node_filesystem_avail_bytes / node_filesystem_size_bytes"):
    for drive, fs_device in FILESYSTEMS.items():
        if labels["device"] == fs_device:
            drive_entry(drives, drive)["free"] = round(value)

for labels, value in query("node_filesystem_size_bytes / 1e12"):
    for drive, fs_device in FILESYSTEMS.items():
        if labels["device"] == fs_device:
            drive_entry(drives, drive)["total_space"] = round(value, 2)

# The drive's own health verdict: 1 = passed, 0 = failed
for labels, value in query("smartctl_device_smart_status"):
    if value == 1:
        health = "PASSED"
    else:
        health = "FAILED"
    drive_entry(drives, labels["device"])["health"] = health


# ---------------------------------------------------------------------------
# Step 2: turn the dict into a list, because the TRMNL markup loops over a list
# After this step `drive_list` looks like:
#   [{"name": "sda", "temperature": 33, "hours": 118, "health": "PASSED"}, ...]
# ---------------------------------------------------------------------------
drive_list = []
for name, info in drives.items():
    row = {"name": name}   # the device name becomes a normal field...
    row.update(info)       # ...next to temperature, hours and health
    drive_list.append(row)

# TRMNL expects everything under "merge_variables".
# Each key inside it becomes a variable in the markup, here {{ drives }}.
payload = {"merge_variables": {"drives": drive_list, "time_of_record": str(datetime.datetime.now())}}


# Show what we are about to send (handy when something looks wrong on the screen).
print(json.dumps(payload, indent=2))


# ---------------------------------------------------------------------------
# Step 3: send the payload to TRMNL with an HTTP POST
# ---------------------------------------------------------------------------
request = urllib.request.Request(
    TRMNL_WEBHOOK,
    data=json.dumps(payload).encode(),
    headers={
        "Content-Type": "application/json",
        # TRMNL's firewall blocks Python's default User-Agent, so we send a normal one.
        "User-Agent": "Mozilla/5.0",
    },
    method="POST",
)
with urllib.request.urlopen(request) as response:
    print("TRMNL answered:", response.status)   # 200 means it was accepted

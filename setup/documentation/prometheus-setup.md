Homelab Prometheus Setup
Dec 1, 2026 · @Rkay
Overview
A single Prometheus server runs in the `monitoring` namespace, reachable at http://monitoring.home, and records SMART disk data from an exporter on the host. Alertmanager, Grafana, node-exporter and kube-state-metrics are not installed yet; they are added one at a time.
[embedded content: Prometheus monitoring architecture · 7 parts]
Steps 1 and 2 are how you reach the UI. Step 3 is how data gets in: Prometheus pulls from the exporter over the LAN IP, never `localhost`.
Prometheus install
Prometheus runs from the official `prometheus-community/prometheus` chart, pinned to version 31.0.0 (Prometheus v3.16.0). Only one file is maintained: `my-values.yaml`.
Principle: the chart ships its own `values.yaml` with a default for every setting. `my-values.yaml` holds only the settings that differ. Everything left out keeps its default. Never copy the full defaults file, and never replace the chart's own `values.yaml` with yours: the templates then crash on missing keys (see Troubleshooting).
Pinning: `--version 31.0.0` makes the same file plus the same command always produce the same result. Upgrades happen on purpose: change the number after reading the chart's release notes.
my-values.yaml
Reconstructed from the setup steps. Compare it against the real file in the repo.
```yaml
# --- Subcharts: all off, only the Prometheus server runs ---
alertmanager:
  enabled: false
kube-state-metrics:
  enabled: false
prometheus-node-exporter:
  enabled: false
prometheus-pushgateway:
  enabled: false

# --- The Prometheus server ---
server:
  persistentVolume:
    storageClass: local-path   # SSD; key is storageClass, not storageClassName
  retentionSize: 7GB           # drop oldest data before the 8Gi volume fills
  route:                       # HTTPRoute, see Network access
    main:
      enabled: true
      parentRefs:
        - name: eg
          namespace: default
          sectionName: http
      hostnames:
        - monitoring.home

# --- Scrape jobs (top level, NOT under server) ---
scrapeConfigs:
  prometheus-pushgateway:      # built-in job for the pushgateway we don't run
    enabled: false
  smartctl:                    # new key = new job named "smartctl"
    static_configs:
      - targets:
          - 192.168.50.85:9633
```
Setting	Default	Why it changed
4 subcharts	enabled	Start with Prometheus alone; add parts deliberately
`server.persistentVolume.storageClass`	cluster default	Keep metrics on the SSD, independent of which class is default
`server.retentionSize`	none (only 15 days)	15 days of data could outgrow the 8Gi volume and crash Prometheus
`server.route.main`	disabled	Reach Prometheus by hostname on the LAN
`scrapeConfigs.prometheus-pushgateway`	enabled	No pushgateway installed, so the job is noise
`scrapeConfigs.smartctl`	(new)	Collect SMART disk data from the host
Commands
```bash
# one-time: register the chart repository
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update

# preview locally, touches nothing in the cluster
helm template prometheus prometheus-community/prometheus --version 31.0.0 -f my-values.yaml > /tmp/out.yaml

# install, or apply any later change to my-values.yaml
helm upgrade --install prometheus prometheus-community/prometheus \
  --version 31.0.0 -n monitoring --create-namespace -f my-values.yaml
```
Config changes need no pod restart. The `configmap-reload` sidecar spots the new config and tells Prometheus to reload, which is why the pod shows `2/2` containers.
Network access
Prometheus is reachable at http://monitoring.home from the LAN. Three pieces line up: Pi-hole resolves the name to the Gateway IP, Envoy Gateway receives the request, and an HTTPRoute matches the hostname to the `prometheus-server` Service.
Piece	Value	Where it is set
Gateway	`eg` in namespace `default`, listener `http`, port 80	Applied earlier with `kubectl apply`
Gateway IP	`192.168.50.200` (MetalLB, layer 2)	Assigned by MetalLB
Route attachment	`allowedRoutes: namespaces: from: All`	Gateway listener, so routes from `monitoring` may attach
HTTPRoute	hostname `monitoring.home`, created by the chart	`server.route.main` in `my-values.yaml`
DNS	`monitoring.home` → `192.168.50.200`	Pi-hole: Local DNS → DNS Records
The route lives in `monitoring` and the Gateway in `default`, so `parentRefs` must name the Gateway's namespace. Without `namespace: default`, Kubernetes looks for `eg` in `monitoring` and finds nothing.
Security: Prometheus has no login. Keep it on the LAN and never route it to the internet.
Test each layer
```bash
# 1. DNS: should answer 192.168.50.200
nslookup monitoring.home <pihole-ip>

# 2. Gateway + route, skipping DNS
curl -H "Host: monitoring.home" http://192.168.50.200/

# 3. Route status: Accepted and ResolvedRefs should be True
kubectl -n monitoring describe httproute | grep -A10 Conditions

# 4. Routes attached to the Gateway (Immich + Prometheus = 2)
kubectl get gateway eg -n default -o jsonpath='{.status.listeners[0].attachedRoutes}'; echo
```
If 1 fails, check Pi-hole. If 1 works but 2 fails, check the HTTPRoute and Gateway. If both work but the browser does not, the computer is not using Pi-hole for DNS.
SMART disk metrics
Disk health reaches Prometheus through smartctl_exporter v0.15.0, running on the host as a systemd service on port 9633. It runs `smartctl` against each disk and serves the results as metrics; Prometheus scrapes it every minute.
Disk	Model	Role
`sda`	WD Red 3TB (WD30EFRX, CMR)	Backup drive, about 70 hours old
`sdb`	WD Red 4TB (WD40EFRX)	Data drive, about 44,000 hours (5 years)
`nvme0n1`	Kingston 512GB (OEM)	System disk
1. Install the binary
```bash
cd /tmp
wget https://github.com/prometheus-community/smartctl_exporter/releases/download/v0.15.0/smartctl_exporter-0.15.0.linux-amd64.tar.gz
tar -xzf smartctl_exporter-0.15.0.linux-amd64.tar.gz
sudo mv smartctl_exporter-0.15.0.linux-amd64/smartctl_exporter /usr/local/bin/
```
2. Run it as a service
Create the unit with `sudo systemctl edit --force --full smartctl-exporter.service`. That command saves to `/etc/systemd/system/` and reloads systemd on save.
```ini
[Unit]
Description=Prometheus exporter for SMART disk data
After=network-online.target

[Service]
ExecStart=/usr/local/bin/smartctl_exporter
Restart=on-failure

[Install]
WantedBy=multi-user.target
```
`[Unit]`: a description, and start once the network is up.
`[Service]`: the full path to the binary (systemd does not search `PATH`); restart if it crashes. It runs as root, which raw disk access needs.
`[Install]`: start at normal boot. `enable` creates a symlink in `multi-user.target.wants/`.
```bash
sudo systemctl enable --now smartctl-exporter
systemctl status smartctl-exporter                          # active (running)
curl -s localhost:9633/metrics | grep -c smartctl_device_attribute   # dozens of lines
```
3. Scrape it from Prometheus
The `smartctl` job in `my-values.yaml` targets `192.168.50.85:9633`, the server's LAN IP. `localhost:9633` does not work: Prometheus runs in a pod with its own network stack, where `localhost` is the pod itself. The exporter has its own job so its metrics carry `job="smartctl"`.
Example queries
```promql
# Temperature per disk (°C)
smartctl_device_attribute{attribute_name="Temperature_Celsius", attribute_value_type="raw"}

# Age per disk (hours)
smartctl_device_attribute{attribute_name="Power_On_Hours", attribute_value_type="raw"}

# Early failure warnings: all should be 0
smartctl_device_attribute{attribute_name=~"Reallocated_Sector_Ct|Current_Pending_Sector|Offline_Uncorrectable", attribute_value_type="raw"}
```
Always filter on `attribute_value_type="raw"`: it is the real counter. The `value`, `worst` and `thresh` types are the vendor's normalised scores.
Verification checklist
Run through this after any install, upgrade or reboot.
[ ] `kubectl -n monitoring get pods,pvc`: the server pod is `2/2 Running` and the PVC is `Bound`
[ ] http://monitoring.home opens the Prometheus UI
[ ] Status → Targets: `prometheus` (localhost:9090) is UP
[ ] Status → Targets: `smartctl` (192.168.50.85:9633) is UP
[ ] Query `smartctl_device` returns 3 disks: sda, sdb, nvme0n1
[ ] Query `prometheus_tsdb_head_samples_appended_total`, Graph tab: the line keeps rising (data is being recorded)
[ ] `systemctl status smartctl-exporter` on the host: active (running), enabled
[ ] Persistence: delete the pod (`kubectl -n monitoring delete pod -l app.kubernetes.io/name=prometheus`); after it returns, the graph history is still there
Troubleshooting and lessons learned
Each problem below came up during this setup; the fix and the underlying idea are worth keeping.
Symptom	Cause	Fix	Lesson
`nil pointer evaluating interface {}.server` on `.Values.serviceAccounts.server.create`	The small values file replaced the chart's own `values.yaml`, so every default vanished	Keep the chart's `values.yaml` intact; pass yours with `-f`	Chart defaults and your overrides are two files with two jobs
A local chart copy (`prometheus-custom`) needed its templates and subcharts maintained	Copying the chart takes over upstream's job	Install from the repo with `--version` and `-f my-values.yaml`	Only fork a chart to change its templates
Target `localhost:9633` DOWN, `connection refused`	`localhost` inside a pod is the pod, not the host	Use the host's LAN IP, `192.168.50.85:9633`	Every pod has its own network namespace
Exporter metrics labelled `job="prometheus"`	Target added to the existing `prometheus` job	A separate `smartctl` key under `scrapeConfigs`	The job name becomes a label on every metric
`Unit file smartctl-exporter.service does not exist`	File never saved in `/etc/systemd/system/`	`sudo systemctl edit --force --full <name>.service`	Packages own `/usr/lib/systemd/system/`; you own `/etc/systemd/system/`
`Invalid section header` on line 1	Unit written as prose instead of INI format	`[Section]` alone on a line, then `Key=Value` lines	Read the log's file:line and the quoted text
NVMe looked empty in the SMART grep	NVMe has no ATA attribute table	Run `smartctl -a /dev/nvme0n1` unfiltered	NVMe reports Percentage Used, Available Spare, Media Errors instead
Two more traps to remember:
A key in the wrong place is silently ignored. `route:` must sit under `server:`; `scrapeConfigs:` must be at the top level. Check with `helm template ... | grep` before upgrading.
A key written twice keeps only the last one. Keep one `scrapeConfigs:` block; `grep -n scrapeConfigs my-values.yaml` should print one line.
Next steps
[ ] Commit `my-values.yaml` and the systemd unit to the homelab Git repo, noting chart version 31.0.0
[ ] Host metrics (CPU, RAM, disk space, temperatures) with node-exporter
[ ] Alert rules for the disks, then Alertmanager to send notifications
[ ] Grafana for dashboards
[ ] smartd on the host to schedule disk self-tests
[ ] Backups (Velero, Garage, restic), monitored by this setup
[ ] Private container registry for our own images, reachable by containerd on the node
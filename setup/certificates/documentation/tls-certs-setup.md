# Homelab TLS Certificates Setup

Dec 3, 2026 · @Rkay

## Overview

`registry.kroup.xyz` is served over HTTPS with a trusted Let's Encrypt certificate, while staying LAN-only. Ownership of `kroup.xyz` is proved through DNS-01 at Porkbun, so no port is opened to the internet. Verified on 2026-12-01: the Gateway serves a production certificate (`issuer: Let's Encrypt, CN=YR2`, `SSL certificate verify ok`).

&#91;embedded content: Certificate issuance with DNS-01 · 7 steps\]

1. The `https-registry` listener and the `cert-manager.io/cluster-issuer` annotation make cert-manager create a Certificate.
2. cert-manager asks the Porkbun webhook to publish a challenge value.
3. The webhook creates the TXT record `_acme-challenge.registry.kroup.xyz` through Porkbun's API.
4. Let's Encrypt reads that TXT record from public DNS.
5. Let's Encrypt signs the certificate and returns it.
6. cert-manager stores certificate and key in the Secret `registry-kroup-xyz-tls` and removes the TXT record.
7. Envoy serves the certificate on port 443 at `192.168.50.200`. Renewal repeats the same steps about 30 days before expiry.

## Components and versions

| Component | Version / name | Namespace | Role |
| --- | --- | --- | --- |
| cert-manager | chart `oci://quay.io/jetstack/charts/cert-manager` v1.21.3 | `cert-manager` | Requests, stores and renews certificates |
| Porkbun webhook (Talinx) | chart `cert-manager-webhook-porkbun` 1.0.0, group `porkbun.talinx.dev` | `cert-manager` | Creates the DNS-01 TXT records through Porkbun's API |
| `porkbun-secret` | Secret, keys `PORKBUN_API_KEY`, `PORKBUN_SECRET_API_KEY` | `cert-manager` | Porkbun credentials, read by the webhook |
| `letsencrypt-staging` | ClusterIssuer, account key in `letsencrypt-staging-account` | cluster-wide | Test certificates (not browser-trusted), generous limits |
| `letsencrypt-prod` | ClusterIssuer, account key in `letsencrypt-prod-account` | cluster-wide | Real, trusted certificates |
| Gateway `eg`, listener `https-registry` | port 443, hostname `registry.kroup.xyz` | `default` | Terminates TLS for the registry |
| `registry-kroup-xyz-tls` | Secret holding `tls.crt` + `tls.key` | `default` | The certificate the listener serves, renewed about 30 days before expiry |

The certificate Secret must live in the Gateway's namespace (`default`): cert-manager does not support cross-namespace certificate Secrets for Gateway listeners.

## Porkbun preparation

`kroup.xyz` is registered at Porkbun and its DNS is hosted there too (nameservers `*.ns.porkbun.com`). cert-manager has no built-in Porkbun support, so a community webhook talks to Porkbun's API.

1. **Create an API key**: porkbun.com → Account → API Access, titled `cert-manager homelab`. Porkbun returns an API key (`pk1_...`) and a secret key (`sk1_...`). Store both in the password manager straight away.
2. **Enable API access for the domain**: Domain Management → `kroup.xyz` → Details → API Access on. Without it, correct keys are still rejected. Leave it off for any other domain, so the key can only change `kroup.xyz`.
3. **Create the Secret** without leaving the keys in shell history:

```bash
read -rsp "Porkbun API key: " PK; echo
read -rsp "Porkbun secret key: " SK; echo

kubectl -n cert-manager create secret generic porkbun-secret \
  --from-literal=PORKBUN_API_KEY="$PK" \
  --from-literal=PORKBUN_SECRET_API_KEY="$SK"

unset PK SK
```

`read -s` hides what is typed, and the command in history contains `$PK` rather than the key. The keys never go into a YAML file or Git.

**Security note:** this key can change any record of `kroup.xyz`. Secrets are only base64-encoded, so anyone who can read Secrets in `cert-manager` can read the key. If it leaks, delete it in Porkbun and create a new one.

## Install

Order matters: cert-manager first, because the webhook's chart uses cert-manager's own resources for its TLS. Before installing, the Gateway API CRDs must exist (`kubectl get crd gateways.gateway.networking.k8s.io`), and no cert-manager leftovers may remain (`kubectl get crd | grep cert-manager` prints nothing).

### cert-manager-values.yaml

```yaml
# Chart: oci://quay.io/jetstack/charts/cert-manager, version v1.21.3

crds:
  enabled: true    # install the CRDs with the chart
  keep: true       # keep them on helm uninstall, so certificates are not deleted with them

config:
  gatewayAPI:
    enabled: true  # create certificates for Gateway HTTPS listeners

# cert-manager checks the TXT record itself before asking Let's Encrypt to verify.
# Ask public resolvers directly, not the cluster -> node -> Pi-hole chain.
extraArgs:
  - --dns01-recursive-nameservers-only
  - --dns01-recursive-nameservers=8.8.8.8:53,1.1.1.1:53
```

```bash
helm install cert-manager oci://quay.io/jetstack/charts/cert-manager --version v1.21.3 \
  -n cert-manager --create-namespace -f cert-manager-values.yaml
kubectl -n cert-manager get pods   # cert-manager, cainjector, webhook: all Running
```

### Porkbun webhook

```bash
helm repo add cert-manager-webhook-porkbun https://talinx.github.io/cert-manager-webhook-porkbun
helm repo update
helm install cert-manager-webhook-porkbun cert-manager-webhook-porkbun/cert-manager-webhook-porkbun \
  --version 1.0.0 -n cert-manager

kubectl -n cert-manager get pods            # a 4th pod: the Porkbun webhook
kubectl get apiservice | grep porkbun       # AVAILABLE must be True
```

The webhook registers as an extension of the Kubernetes API under `porkbun.talinx.dev`. cert-manager reaches it through the API server, never directly.

## ClusterIssuers

One cert-manager serves both issuers. Staging and production are separate Let's Encrypt accounts, so each keeps its own account key. Only three fields differ between them.

| Field | Staging | Production |
| --- | --- | --- |
| `metadata.name` | `letsencrypt-staging` | `letsencrypt-prod` |
| `spec.acme.server` | `https://acme-staging-v02.api.letsencrypt.org/directory` | `https://acme-v02.api.letsencrypt.org/directory` |
| `privateKeySecretRef.name` | `letsencrypt-staging-account` | `letsencrypt-prod-account` |

### clusterissuer-prod.yaml

```yaml
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: letsencrypt-prod
spec:
  acme:
    server: https://acme-v02.api.letsencrypt.org/directory
    email: <your email>
    privateKeySecretRef:
      name: letsencrypt-prod-account   # ACME account key, not a certificate
    solvers:
      - dns01:
          webhook:
            groupName: porkbun.talinx.dev   # must match the webhook's APIService group
            solverName: porkbun
            config:
              apiKey:
                name: porkbun-secret
                key: PORKBUN_API_KEY
              secretApiKey:
                name: porkbun-secret
                key: PORKBUN_SECRET_API_KEY
```

`kubectl get clusterissuer` showing `READY True` only means the Let's Encrypt account is registered. The Porkbun chain is tested by the first real certificate.

### Test certificate (staging)

Test new setups against staging first: production has rate limits, and a broken setup that keeps retrying can hit them.

```yaml
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: registry-test
  namespace: default
spec:
  secretName: registry-test-tls
  issuerRef:
    name: letsencrypt-staging
    kind: ClusterIssuer
  dnsNames:
    - registry.kroup.xyz
```

```bash
kubectl apply -f test-certificate.yaml
kubectl get certificate,certificaterequest,order,challenge -n default -w
```

The chain runs Certificate → CertificateRequest → Order → Challenge. When it is `READY True`, clean up both objects: deleting a Certificate does not delete its Secret.

```bash
kubectl -n default delete certificate registry-test
kubectl -n default delete secret registry-test-tls
```

## Gateway HTTPS listener and Zot route

The Gateway gets one annotation and a second listener. cert-manager sees the annotation, creates a Certificate named after `certificateRefs`, and keeps it renewed. The existing `http` listener stays for Immich and Prometheus.

The applied config can be recovered at any time with `kubectl apply view-last-applied gateway eg -n default`.

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: eg
  namespace: default
  annotations:
    cert-manager.io/cluster-issuer: letsencrypt-prod
spec:
  gatewayClassName: eg
  listeners:
    - name: http
      port: 80
      protocol: HTTP
      allowedRoutes:
        namespaces:
          from: All
    - name: https-registry
      hostname: registry.kroup.xyz     # required
      port: 443
      protocol: HTTPS
      allowedRoutes:
        namespaces:
          from: All
      tls:
        mode: Terminate                # required; TLS ends at Envoy
        certificateRefs:
          - name: registry-kroup-xyz-tls   # required; Secret in the Gateway's namespace
```

A listener missing `hostname`, `mode: Terminate` or `certificateRefs` is skipped silently: no certificate and no error. Envoy Gateway adds port 443 to the Gateway's LoadBalancer Service automatically, and MetalLB serves it on `192.168.50.200`.

### Zot route (zot-values.yaml)

```yaml
httproute:
  enabled: true
  parentRefs:
    - name: eg
      namespace: default
      sectionName: https-registry   # HTTPS only
  hostnames:
    - registry.kroup.xyz
  pathType: PathPrefix
```

`sectionName: https-registry` keeps the registry off plain HTTP. Without it, the route would also attach to the `http` listener, which has no hostname and therefore accepts any name.

## DNS

`registry.kroup.xyz` resolves only inside the LAN. Public DNS at Porkbun has no record for it, and `192.168.50.200` is a private address that cannot be reached from the internet. This is split-horizon DNS: the same name gets different answers depending on who asks.

| Asked by | Answer |
| --- | --- |
| Internet (8.8.8.8, 1.1.1.1) | no A record for `registry.kroup.xyz` |
| Pi-hole (LAN) | `192.168.50.200`, via Local DNS → DNS Records |

Let's Encrypt never visits `registry.kroup.xyz`. For DNS-01 it only reads the temporary TXT record at `_acme-challenge.registry.kroup.xyz`, which the webhook creates and deletes.

### Node resolution (open)

containerd pulls images on the host, not inside a pod. It uses the node's resolver (systemd-resolved, `127.0.0.53`), which forwards to `192.168.50.113` on interface `enp5s0`. As of 2026-12-01, that server answered `NOERROR` with no A record, forwarding the question to public DNS, so pulls fail with `no such host`.

The Pi-hole web UI runs at `192.168.50.113:30090`, a Kubernetes NodePort, so its DNS may be published separately from the UI. The fix is to make the node query the Pi-hole instance that holds the record (netplan `nameservers` on `enp5s0`, or the router's DHCP DNS setting). `/etc/hosts` was rejected as hardcoding.

## Verification

Run these in order; each one tests one layer.

```bash
# 1. cert-manager and webhook healthy
kubectl -n cert-manager get pods
kubectl get apiservice | grep porkbun
kubectl get clusterissuer                          # both READY True

# 2. Certificate issued and current
kubectl -n default get certificate registry-kroup-xyz-tls
kubectl -n default get secret registry-kroup-xyz-tls -o jsonpath='{.data.tls\.crt}' \
  | base64 -d | openssl x509 -noout -subject -issuer -dates

# 3. TLS served by the Gateway, skipping DNS
curl -v --resolve registry.kroup.xyz:443:192.168.50.200 https://registry.kroup.xyz/v2/ 2>&1 \
  | grep -iE 'issuer|subject|verify|HTTP/'

# 4. DNS on the node (what containerd uses)
resolvectl query registry.kroup.xyz                # expect 192.168.50.200

# 5. A pull the way Kubernetes does it
sudo crictl pull registry.kroup.xyz/trmnl-homelab-push:0.1
```

Verified on 2026-12-01: step 3 returned `issuer: O=Let's Encrypt; CN=YR2`, `SSL certificate verify ok`, and HTTP/2. Step 4 still failed (see DNS).

## Troubleshooting and lessons learned

| Symptom | Cause | Fix / lesson |
| --- | --- | --- |
| `helm repo add` for the pabloa webhook: `index.yaml 404` | That fork never published a Helm repo; its README URL was copied from the original | Use the Talinx chart, which publishes a real repo. Community webhooks come and go |
| Only 3 pods after installing the "webhook" | `cert-manager-webhook` is cert-manager's own validation webhook, not the Porkbun one | Look for a 4th pod and `kubectl get apiservice \| grep porkbun` |
| Challenge stuck on `Waiting for DNS-01 challenge propagation` for about 30 min | Public resolvers cached "no record" from an early lookup. Porkbun's SOA negative TTL is 1800 s | Wait it out; cert-manager keeps checking. `dig +short SOA kroup.xyz @8.8.8.8`, last field = negative TTL |
| `Presented: true` but still pending | The webhook succeeded; only public DNS lagged | Compare `dig +short TXT _acme-challenge.registry.kroup.xyz @8.8.8.8` with the challenge key |
| Certificate shows `Issuing ... Secret does not exist` | Normal: that is the trigger for issuing, not an error | Watch `certificate,order,challenge -w` |
| Pod `ImagePullBackOff`: `lookup ... on 127.0.0.53:53: no such host` | The node's DNS server does not know the name. TLS cannot help before a name resolves | Fix node DNS (see DNS). The error now shows `https://`, so TLS itself is fine |
| `dig +noall +authority SOA` printed nothing | A direct SOA query returns the answer section, which that flag hides | Use `dig +short SOA <domain>` |

Two general rules learned along the way:

- **Deleting a Certificate keeps its Secret.** cert-manager does this on purpose; remove both when cleaning up.
- **Test against staging first.** Production has rate limits; staging lets a broken setup fail cheaply.

## Open items and next steps

- [ ] Node DNS: point `enp5s0` at the Pi-hole instance that holds `registry.kroup.xyz`, then confirm with `resolvectl query` and `crictl pull`
- [ ] Update the trmnl chart's `image:` to `registry.kroup.xyz/trmnl-homelab-push:0.1` and redeploy
- [ ] Retire the plain-HTTP path: remove `registry.home` from the Zot route, the Pi-hole record, Docker Desktop `insecure-registries` and `/etc/containerd/certs.d/registry.home:80/`
- [ ] Logins in Zot (`htpasswd` + access control: push for the owner, anonymous pull), only after the HTTP path is gone
- [ ] Alert on certificate expiry in Prometheus, as a safety net if renewal fails
- [ ] Commit the values files and manifests (no Secrets) to the homelab Git repo
- [ ] Later: HTTPS for Prometheus, Grafana and Immich, for example one wildcard certificate for `*.kroup.xyz`

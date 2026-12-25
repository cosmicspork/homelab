# homelab

GitOps-managed Kubernetes cluster running on DigitalOcean. Flux watches this repo's `main` branch and reconciles the cluster state continuously.

> Personal homelab — published for reference, not maintained as a public project. No support, no warranty.

## Cluster overview

| Component | Detail |
|---|---|
| Provider | DigitalOcean Kubernetes, `ams3` (moved from `nyc1` in November 2026, when nyc1 ran out of capacity to replace nodes) |
| Storage class | `do-block-storage-retain` (block volumes survive PVC deletion — manual cleanup required) |
| Backups | VolSync (restic) copies stateful volumes to Cloudflare R2 (see Backups) |
| Ingress | Cloudflare Tunnel (`cloudflared`, outbound only; no load balancer) for HTTP. The one exception is the Minecraft NodePort (30565), admitted by its own cloud firewall |
| Auth | Cloudflare Access on `rss`, `tracon-node`, `mc-wake`, `grafana`, `agents` (with Managed OAuth) and `k8s` (the Kubernetes API) |
| Network | A NetworkPolicy on every app pod (only tracon-node keeps open egress, for its proxies), plus a CiliumNetworkPolicy where a pod needs the API server; Pod Security Admission labels on each app namespace |
| TLS | Public: Cloudflare edge |
| GitOps | Flux v2 |
| Secrets | SOPS + age |
| Domain | `0x69.xyz` |

## Applications

| App | URL | How deployed |
|---|---|---|
| cloudflared | n/a | Raw Deployment + ConfigMap (hostname routes) |
| Immich | `immich.0x69.xyz` | Helm chart (immich-charts), custom Postgres sidecar |
| FreshRSS | `rss.0x69.xyz` | Raw Deployment + PVC |
| Minecraft (Hearth & Hollow) | `mc.0x69.xyz` (game), `mc-wake.0x69.xyz` | Raw StatefulSet + PVC on a 0-1 node pool, mc-router, wake page |
| external-dns | n/a | Helm chart (kubernetes-sigs), Cloudflare provider |
| Monitoring | `grafana.0x69.xyz` | kube-prometheus-stack Helm chart (Prometheus, Alertmanager, Grafana, kube-state-metrics, node-exporter), Loki and Alloy Helm charts, PVCs |
| pager relay | `pager.0x69.xyz` | Raw Deployment + PVC |
| proton-local-api | n/a | Raw Deployment + PVC; a Proton Mail and Calendar API for tracon-node and the ledger's receipt intake (a CronJob beside it) |
| svastha relay | `svastha-relay.0x69.xyz` | Raw Deployment + PVC |
| svastha node | n/a | Raw Deployment + PVC (identity seed); a trusted processing client for a vault, reaching no hostname of its own |
| agentgateway | `agents.0x69.xyz` | Raw Deployment + ConfigMap (standalone mode, no controller) |
| cluster-mcp | n/a (`agents.0x69.xyz/mcp/cluster`, through agentgateway) | Two raw Deployments: kubernetes-mcp-server and mcp-grafana, read-only |
| tracon node | `tracon-node.0x69.xyz`, `tracon-mesh.0x69.xyz` (the mesh's home) | Raw Deployment + PVC, RBAC for sandbox pods it no longer runs (see [tracon node placement](#tracon-node-placement)) |

### cloudflared
The cluster's only way in. Two replicas hold outbound connections to Cloudflare for the `homelab` tunnel, and `kubernetes/apps/production/cloudflared/config.yaml` maps each public hostname to its Service (generated into a hash-suffixed ConfigMap, so a change rolls the pods). The tunnel credentials are the SOPS secret beside the Deployment. Access applications and service tokens live in the Zero Trust dashboard, not in this repo.

### Kubernetes API
The control plane firewall is on with an empty allowlist, so only the cluster's own nodes and DigitalOcean reach the API server directly. `kubectl` and `flux` on a workstation go through the tunnel instead: `k8s.0x69.xyz` is a TCP route to `kubernetes.default.svc`, behind its own Access application (and cloudflared's check of that application's AUD tag, like every Access hostname). Nothing in it depends on the workstation's address.

TLS runs end to end between `kubectl` and the API server, and `kubectl` still authenticates with its DO credentials, so Access is a second gate in front of the API's own. The workstation runs a local forwarder and points its kubeconfig at it:

```bash
cloudflared access tcp --hostname k8s.0x69.xyz --url 127.0.0.1:6443   # dotfiles: k8s-api-tunnel.service
kubectl config set-cluster do-ams3-homelab-ams3 --server=https://127.0.0.1:6443 \
  --tls-server-name=<cluster id>.k8s.ondigitalocean.com
```

`--tls-server-name` keeps certificate verification against the name the API server's certificate carries. The first connection opens a browser for the Access login; the token is cached under `~/.cloudflared/` until the session expires. Any `doctl kubernetes cluster` command that writes credentials sets the server back to the public endpoint: `kubeconfig save`, and `update` unless it is given `--update-kubeconfig=false`. Rerun `set-cluster` after one.

To get in without the tunnel (Cloudflare down, say), add an address to the firewall for the duration. This `update` also points kubeconfig at the public endpoint, which is what you want while the tunnel is down:

```bash
doctl kubernetes cluster update <cluster> --enable-control-plane-firewall=true \
  --control-plane-firewall-allowed-addresses <ip>/32
```

Afterwards, clear the list (an empty value leaves the firewall on with no outside address), check it, and rerun `set-cluster`:

```bash
doctl kubernetes cluster update <cluster> --update-kubeconfig=false \
  --enable-control-plane-firewall=true --control-plane-firewall-allowed-addresses ""
doctl kubernetes cluster get <cluster> -o json | jq '.[0].control_plane_firewall'   # enabled, []
```

### Immich
Reachable without Access: the mobile app can't complete a browser login, so Immich's own login is the gate. Its NetworkPolicies confine the server to its database, its queue and the internet. Uses the official Helm chart with a self-managed Postgres deployment (`ghcr.io/immich-app/postgres`) that includes the Postgres extensions Immich requires. Machine learning is disabled. Library data is on a 100Gi PVC. The Postgres image version should be kept in sync with the Immich app version — check the official Immich docker-compose release for the matching tag.

### FreshRSS
Simple raw Deployment. Feeds refresh every 30 minutes via internal cron.

### Minecraft (Hearth & Hollow)
A whitelisted server for the [Hearth & Hollow](https://github.com/cosmicspork/hearth-and-hollow) modpack (`itzg/minecraft-server` with the release's server pack), scaled to zero when nobody plays:

- **mc-router** listens on the `minecraft` NodePort. While the server sleeps it answers the server list itself, with a "waking up" message while a wake is in progress. A login scales the `hearth` StatefulSet to 1 and kicks the player with a "waking up" message, and an hour with nobody connected scales it back to 0. It owns the replica count, so the StatefulSet has no `replicas` for Flux to reset.
- **The server** runs alone on the `minecraft-premium` node pool (`s-4vcpu-8gb-amd`, premium AMD for single-thread speed, autoscaled 0-1, label and taint `workload=minecraft`), so that node exists only while someone plays. From asleep, a join takes roughly the new node's boot, the volume attach, the image pull and about 30 s of server start.
- **The wake page** (`mc-wake.0x69.xyz`) shows whether the server is up and wakes it, so it boots while players launch the game. It does that by logging in to mc-router the way a client would, so it needs no API access. It sits behind Access because it is optional: joining wakes the server too, so the game itself stays reachable without a login, and only the players in the Access policy can wake it from the page.
- **DNS**: external-dns publishes `mc.0x69.xyz` (the node mc-router runs on) and the `_minecraft._tcp` SRV record for the NodePort as DNS-only Cloudflare records, and republishes them when an upgrade replaces the node.
- **Metrics**: `mc-monitor` pings the `hearth` Service each minute for Prometheus (see Monitoring): whether it answers, its response time and players online. It goes around mc-router, so its pings never keep the server awake.
- **Updates**: Renovate tracks the pack's GitHub releases through `PACK_VERSION` and never automerges them (or the itzg images): a pack release is merged once CurseForge has approved the matching client.

Outside this repo: the `minecraft-premium` node pool, the `homelab-minecraft` cloud firewall (TCP 30565 inbound on the cluster's worker tag; the DOKS-managed firewall admits nothing from outside), the Cloudflare API token in `external-dns/secret.yaml` (Zone:DNS:Edit and Zone:Zone:Read on `0x69.xyz`), the proxied `mc-wake` tunnel CNAME, and the `mc-wake` Access application (its policy lists the players).

The world lives on the `hearth-data` volume. The pod's `world-guard` init container waits until `/data/world/level.dat` exists, so an empty volume never generates a new world: to import one, copy it in with `kubectl cp <world-dir> minecraft/hearth-0:/data/world -c world-guard` while the guard is waiting. VolSync copies the whole volume to R2 every 6 hours, reading it live (see Backups): exact while the server sleeps, possibly mid-save while someone plays. The pack's own Simple Backups mod is turned off here by `simplebackups-common.toml`, which the server copies into its config on every start; its zips only duplicated that and filled the volume.

Server console commands (game rules, Chunky, `whitelist add`) go through `kubectl -n minecraft exec hearth-0 -c server -- mc-send-to-console <command>` while it is awake; output lands in the pod log.

### tracon mesh home
tracon-node is the mesh's home: it serves the hub's routes itself (`[mesh] home = true`) on port 7430, published open as `tracon-mesh.0x69.xyz`. That listener answers only `/v0/*` and `/health`; every request is signed by a member node, and DigitalOcean sandboxes reach this node through it as a WebSocket relay (`home_relay_domain`, which needs no DNS). Home holds the operator key, so it signs policy, the node list and the channels' records, and a browser signed in here is signed in on every node ("Sign in at home").

The mesh moved here from the standalone `tracon-hub` on 2026-12-05 (`tracon mesh move-home`, run at this node over a port-forward with its operator token: the route accepts only a loopback caller). Every member followed and the hub was removed. A member that missed the move needs `[mesh] hub_url = "https://tracon-mesh.0x69.xyz"` set by hand. This node's own `hub_url` names its home URL too: 0.69.0 refuses `digitalocean.relay` without one, so `move-home` could not write it. The hub's volume (`tracon-hub-data`, retain class) and its restic repository in R2 were kept as a fallback; delete the released PersistentVolume, the DigitalOcean volume and the repository once nothing needs them.

### tracon node placement
tracon-node is a control plane first: it serves the phone, holds the sessions and brokers their credentials, and places every session and check on DigitalOcean's Harness Runtime (`[placement] digitalocean = "prefer"`). It builds no images. It takes DigitalOcean templates from bazzite (`[digitalocean.templates] source = "peer"`, `builder = "bazzite"`), which builds them with Podman and pushes their sources to the one `tracon-do-sandbox` repository in DOCR; until bazzite has made a repository's template (it has to be awake once after a recipe, lockfile or release changes), that repository's sessions run in the base's and do their own `prepare`. Each repository's recipe is the `personal` channel's record, signed by the operator key, so both nodes run the same one; change it in Settings › Channels › Repositories or with `tracon repo set`, not in `node.toml`.

Nothing runs on the cluster. There is no sandbox node pool (the `tracon-sandbox` pool was removed in December 2026: a fallback session brought up a 16 GiB node for work DigitalOcean already takes), and a sandbox pod without one would land beside immich and the rest on the general node, where a `just check` peaking at about 3.9 GiB was once evicted for memory pressure. `[placement.channel.personal.require] tier = ["microvm"]` keeps every session of the channel off the cluster: DigitalOcean's sandboxes are microVMs, the cluster's are containers. When DigitalOcean is full (`[digitalocean] max_sessions`) or down, a session is refused rather than placed here. The node's Role and `clusterrole-capacity.yaml` still grant what a node that runs sandbox pods needs, so lifting the requirement is a config change alone.

**The seed is not the live config.** The `seed-config` init container copies `configmap.yaml` onto the state volume only when `/state/config/tracon/node.toml` is missing; after that the node owns the file (enrolment, providers, settings edits all write to it). Repository setups, channel bindings, policy and which plugin releases run are not in it at all: they are records signed by the operator key and replicated to the mesh. Don't move it aside to reseed: that would lose all of those.

Change the live file through the node's own config API, not with `kubectl exec`: the node's Settings page, or `PATCH /api/config` over a port-forward, which the node treats as a request at the node (no passkey). An edit names the hash it was decided against, is loaded and checked before it is written, and is recorded in the config audit log; if a restart then can't start on the file, the node puts `node.toml.last-good` back after a few failed starts.

```bash
kubectl -n tracon-node port-forward deploy/tracon-node 17420:7420 &
hash=$(curl -s http://127.0.0.1:17420/api/config | jq -r .hash)
curl -s -X PATCH http://127.0.0.1:17420/api/config \
  -H 'Content-Type: application/json' -d '{
    "expected_hash": "'"$hash"'",
    "ops": [
      {"op": "set", "key": "runtime.kubernetes.resources.command",
       "value": {"memory_request": "4Gi", "memory_limit": "6Gi"}}
    ]
  }'
```

Operations are `set`, `remove`, `insert` and `reorder`, on dotted `node.toml` paths (`repo[2].egress`). The answer lists the keys it changed and whether they wait for a restart (`restart_required`); the pool, resources and provider models do.

### agentgateway
The door for outside agents, Claude's custom connectors first: [agentgateway](https://agentgateway.dev) in standalone mode, one process reading `kubernetes/apps/base/agentgateway/config.yaml`. Each route is a connector of its own in Claude:

| Connector URL | Serves |
|---|---|
| `https://agents.0x69.xyz/mcp/tracon` | tracon-node's door for remote agents |
| `https://agents.0x69.xyz/mcp/cluster` | the Kubernetes API, Prometheus and Loki, read-only (see [cluster-mcp](#cluster-mcp)) |

Nothing answers on `/mcp` itself.


- **Sign-in** is Cloudflare Access with **Managed OAuth** turned on in the `agents` application. Access is the OAuth server: it answers an unauthenticated call with a 401 and `resource_metadata`, serves the protected-resource and authorization-server metadata, registers clients (Claude's callback, `https://claude.ai/api/mcp/auth_callback`, is in its allowed redirect URIs) and issues opaque 15-minute tokens with refresh. It forwards each call with its own Access JWT in `Cf-Access-Jwt-Assertion`.
- **Checks**: cloudflared checks that JWT against the application's AUD, like every Access hostname, and the gateway checks it again (issuer, AUD, signing keys) and admits only the email in its secret. A rate limit applies per user. A route takes no policy from another, so a new one has to repeat these checks (`config.yaml` does it with YAML anchors).
- **tracon** (`/mcp/tracon`): tracon-node's door for remote agents (`[remote]`, port 7427, `/mcp/remote/personal`). The gateway signs every call on this route, and on no other, with its own ES256 key (`backendAuth.jwtSign`, the `agentgateway-tracon-key` Secret, mounted as a file) and the node checks it against `[[remote.gateway]] "homelab"`'s public key on its state volume. v1.8.1 signs static claims only, so every agent behind the gateway is the one subject `claude`, the lane `remote:homelab/claude` on the node. The door offers content tools only (issues, documents, memories, work items, plugin tools) and the node's signed policy decides each call, so the gateway passes every tool it lists; the node never sees the operator token from here. Its **Remote agents** list shows the calls, and `tracon remote stop personal` refuses them without touching the gateway.
- **Rotating the key**: make a P-256 key in PKCS#8 (`openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256`; v1.8.1 refuses the SEC1 form `openssl ecparam -genkey` writes), put the private half in the Secret, write the public half (`openssl pkey -pubout`) over `/state/config/tracon/secrets/remote/homelab.pem` and restart the node. The gateway's `ttl` stays at least 10s under the node's `max_ttl_secs`: it signs `exp - iat` as the ttl plus 10s.
- **Logs and metrics**: one JSON line per request on stdout (email, MCP method, target, tool, status, duration), and Prometheus metrics on 15020, scraped through the ServiceMonitor beside its Service. Logs are not kept beyond the pod's.

Outside this repo: the `agents` Access application (its policy, Managed OAuth settings and AUD tag, which the tunnel config and `config.yaml` must match) and the proxied `agents` tunnel CNAME.

### cluster-mcp
Two MCP servers that let an agent look at the cluster and its metrics. agentgateway serves both at `/mcp/cluster` and prefixes each tool with its server's name (`kubernetes_pods_list`, `grafana_query_prometheus`). Neither has a login of its own: only agentgateway's pod can reach them (their NetworkPolicies), and it has checked the caller. If one is down, the other's tools keep working.

- **[kubernetes-mcp-server](https://github.com/containers/kubernetes-mcp-server)** reads the Kubernetes API as its own ServiceAccount. What it may read is decided by RBAC (`rbac.yaml`), not by its config: the built-in `view` role, plus get/list/watch on nodes, persistent volumes, storage classes and attachments, VolSync's sources and destinations, volume snapshots, Cilium network policies and the Prometheus Operator's objects. It cannot read Secrets or RBAC objects, exec into a pod, or use `nodes/proxy` (whose "get" is enough to run commands in any pod). `view` does include ConfigMaps and pod logs, so anything sensitive in those can end up in a chat.
- **[mcp-grafana](https://github.com/grafana/mcp-grafana)** queries Prometheus and Loki, and reads alerts and dashboards, through Grafana as a service account with the Viewer role. Only the tool groups for those are on, without the ones that write.

**The Grafana token** is in `grafana-token-secret.yaml`. To make or replace it: in Grafana, Administration > Users and access > Service accounts, add one named `mcp-grafana` with the role Viewer (or open it), add a token, and put it in place of the value of `token`:

```bash
sops kubernetes/apps/base/cluster-mcp/grafana-token-secret.yaml
```

mcp-grafana reads the file on every request, so once Flux has applied the change it is picked up within a minute or two, with no restart. A token Grafana doesn't accept fails the `grafana_*` calls with a 401 and nothing else. The service account lives on Grafana's volume, which is not backed up, so a rebuilt cluster needs a new one.

### proton-local-api
[proton-local-api](https://github.com/cosmicspork/proton-local-api) holds a Proton session and serves its mail and calendar as a JSON API on port 4531, to tracon-node's pod and the `ledger-intake` job beside it, and nothing else (its NetworkPolicy). It has no hostname. Callers send the API token in `Authorization: Bearer` and use a Service name in `PROTON_LOCAL_API_API_HOSTS` (`proton-local-api.proton-local-api.svc.cluster.local:4531`); both tokens are in `secret.yaml`. Writes are on (`PROTON_LOCAL_API_ALLOW_WRITES`) and need the write token, which tracon-node lends to mail-review's `draft_save` only on a call allowed on a card.

- **Unsealing** happens on the admin page, which listens on the pod's loopback only: `kubectl -n proton-local-api port-forward deploy/proton-local-api 4530`, then open http://localhost:4530. Keys are only ever in memory, so every start is sealed and the data routes answer 423 until the mailbox password is entered again. The pod never signs in with a password: the session is created at home and its `session.json` copied into `/data/state` with the Deployment scaled to 0. The `ProtonLocalApiStarted` alert mails after each start for that reason, and Renovate's bumps for this image are not automerged, so merge them when you can unseal.
- **The volume** holds the session and the cache, and is not backed up (see Backups). The service keeps its state in `/data/state`, a directory it creates and sets to 0700 at every start; `fsGroup` lets it create that directory in the volume's root-owned root, so no root container is needed.

- **Ledger intake** (`ledger-intake-cronjob.yaml`) runs the private ledger repo's receipt intake every 30 minutes: it reads receipt mail with the API token, opens or updates the ledger's intake PR with `GH_TOKEN` (`ledger-intake-secret.yaml`, a fine-grained token for that repo only: contents and pull requests), and labels each email in-process, failed or done with the write token, archiving done mail. The image (`ghcr.io/cosmicspork/ledger-intake:main`) holds tools only and fetches the ledger's and cuenta's `main` on each run, so a merged intake change applies on the next run. A pass that is stopped exits 1; a sealed service is not a failure. `LedgerIntakeNotSucceeding` mails once no pass has succeeded for two hours, and the cluster's `KubeJobFailed` leaves these jobs out (`monitoring/jobs-prometheusrule.yaml`). Its state is on `ledger-intake-data`, not backed up: a fresh volume only means the next pass labels the receipts since the ledger's `since` again. A pass now: `kubectl -n proton-local-api create job --from=cronjob/ledger-intake intake-now`.

### Monitoring
Metrics, alerts and dashboards from the [kube-prometheus-stack](https://github.com/prometheus-community/helm-charts/tree/main/charts/kube-prometheus-stack) chart, one release in `monitoring`. It answers sizing questions (how much each pod uses against what it reserves, how heavy tracon's harness pods are, how often the Minecraft server is awake) and mails when something is wrong. metrics-server only answers `kubectl top` for the current moment; this keeps 90 days.

- **Prometheus** scrapes every 30 s and stores 90 days, or 4 GB if that comes first, on a 5Gi volume. Its targets: each kubelet and its cAdvisor (per-container CPU, memory, network, disk), kube-state-metrics, node-exporter, CoreDNS, the stack's own parts, and whatever an app declares. It scrapes kubelets directly with `nodes/metrics`, not through the API server's node proxy, which would need `nodes/proxy`. The control plane is DigitalOcean's and cannot be scraped, so those targets and their rules are off.
- **The Prometheus Operator** turns objects into Prometheus' config. An app that exposes metrics keeps a `ServiceMonitor` beside its Service (`minecraft/mc-monitor.yaml`, `agentgateway/service.yaml`), and one that wants an alert keeps a `PrometheusRule` the same way; Prometheus picks up every one in the cluster, whatever its labels. The scrape also needs an ingress rule in the app's NetworkPolicy and an egress rule in `monitoring/networkpolicy.yaml`. The operator's CRDs are a release of their own under `infrastructure/controllers/prometheus-operator-crds`, so that the apps Kustomization never meets a kind the cluster does not know; keep it at the operator version the stack ships.
- **Alertmanager** mails every alert through Mailgun, grouped by namespace and alert name, and again when it resolves. Its whole config is the SOPS secret `monitoring/alertmanager-secret.yaml`, because it holds the SMTP login and the address. The chart's rules are on except the control plane's; `Watchdog`, which fires all the time to prove the path works, is routed nowhere. Silences live in the pod and are lost on a restart.
- **Grafana** is the only one with a hostname: `https://grafana.0x69.xyz`, behind Access. It has Prometheus, Alertmanager and Loki (see Logs) as data sources and the chart's dashboards (cluster, namespace, pod, node, the stack itself). Dashboards made in the UI are on a 1Gi volume.
- **kube-state-metrics** turns object state into series: requests and limits, restarts, phases, replica counts, and labels (`kube_pod_labels`, limited to `app` and the `tracon.dev/*` keys; `kube_node_labels`, limited to the node pool).
- **node-exporter** runs on every node, tainted pools included, for host CPU, memory, disk and network. It needs the host's `/proc`, `/sys`, root filesystem, network and PID namespace, so it has a namespace of its own, `node-exporter`, at Pod Security `privileged`.
- **mc-monitor** lives in the `minecraft` namespace (see above).

Sign-in is Access alone. Grafana verifies the token Access attaches to each request (`Cf-Access-Jwt-Assertion`) against the team's signing keys and signs the person in under its email, as an admin of the one organisation; cloudflared has already checked the token's audience (`originRequest.access` in the tunnel config), so the route fails closed if the Access application is ever missing or changed. Only cloudflared, Prometheus and mcp-grafana (see [cluster-mcp](#cluster-mcp)) can reach Grafana's port. A port-forward carries no token and gets Grafana's login form, for the `admin` user in `monitoring/grafana-secret.yaml`. Outside this repo: the proxied `grafana` tunnel CNAME and its Access application, whose team name and AUD tag the tunnel config must match.

Prometheus' and Alertmanager's own pages (targets and rule state, silences) have no hostname:

```bash
kubectl -n monitoring port-forward svc/grafana 3000:80
kubectl -n monitoring port-forward svc/kube-prometheus-stack-prometheus 9090
kubectl -n monitoring port-forward svc/kube-prometheus-stack-alertmanager 9093
```

Starting points (PromQL, in Grafana's Explore):

```
# Node memory in use, by node
node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes
# Memory used against requested, per namespace
sum by (namespace) (container_memory_working_set_bytes{container!=""})
  / sum by (namespace) (kube_pod_container_resource_requests{resource="memory"})
# Each tracon harness pod's memory, peak over the window
max_over_time(container_memory_working_set_bytes{namespace="tracon-node", container!=""}[1d])
# When the Minecraft server was awake, and who was on
kube_statefulset_replicas{namespace="minecraft", statefulset="hearth"}
minecraft_status_players_online_count
# What is firing
ALERTS{alertstate="firing"}
```

### Logs
Every pod's stdout and stderr, kept 30 days, for reading what happened after the pod that wrote it is gone (the agent gateway's request log above all).

- **Alloy** runs on every node, tainted pools included, in the `log-collector` namespace. It asks the API server which pods are on its node, tails their files under `/var/log/pods`, follows the kubelet's rotation, and sends each line to Loki labelled with `namespace`, `pod`, `container` and `app` (the pod's `app.kubernetes.io/name` label, or else `app`). Its read positions are in `/var/lib/alloy` on the node, so a restart neither drops nor repeats lines. Reading the node's files needs a hostPath mount and root, so `log-collector` is at Pod Security `privileged`; it holds nothing else, and Alloy's NetworkPolicy lets it reach only DNS, Loki and the API server (for pod metadata).
- **Loki** (one process, in `monitoring`) stores them on a 5Gi volume and drops what is older than 30 days. A day of the whole cluster's logs was about 11MiB before compression in December 2026. Not backed up, like metrics. It has no hostname and no login: only Alloy, Grafana and Prometheus can reach it.

Read them in Grafana: Explore, data source Loki, or the Logs drilldown. Starting points (LogQL):

```
# The agent gateway's calls
{namespace="agentgateway"} | json | mcp_method_name != ""
# Errors anywhere
{namespace=~".+"} |~ "(?i)error"
# One app's logs
{namespace="tracon-node"}
# Lines per namespace, as a rate
sum by (namespace) (rate({namespace=~".+"}[5m]))
```

To skip Grafana:

```bash
kubectl -n monitoring port-forward svc/loki 3100
curl -G localhost:3100/loki/api/v1/query_range --data-urlencode 'query={namespace="tracon-node"}'
```

## Repository structure

```
kubernetes/
  clusters/production/       # Flux entrypoint — bootstrapped by `flux bootstrap`
    flux-system/             # Auto-generated by Flux (do not edit)
    infrastructure.yaml      # Flux Kustomization for infrastructure/controllers
    apps.yaml                # Flux Kustomization for apps/production
  infrastructure/
    controllers/             # Cluster-wide operators and controllers
      metrics-server/        # Resource Metrics API (kubectl top); HelmRelease lives in kube-system
      volsync/               # Volume backups to R2 (restic mover); sources live in each app's backup.yaml
      prometheus-operator-crds/  # ServiceMonitor, PrometheusRule and the operator's other CRDs
  apps/
    base/                    # Environment-agnostic base manifests
                             # (<app>/restore/: Component that fills the app's volumes from R2)
      cloudflared/
      immich/
      freshrss/
      minecraft/             # Hearth & Hollow server, mc-router, the wake page and mc-monitor
      external-dns/          # Cloudflare DNS records for NodePort Services
      monitoring/            # kube-prometheus-stack (Prometheus, Alertmanager, Grafana), Loki
      cluster-mcp/           # MCP servers for the Kubernetes API and Grafana, behind agentgateway
      pager/                 # pager's relay
      proton-local-api/      # Proton mail and calendar API for tracon-node
      svastha-relay/
      svastha-node/
      tracon-node/           # the node and its sandbox RBAC
    production/              # Production overlays and environment-specific resources
      cloudflared/           # Tunnel config (config.yaml): public hostname -> Service
      immich/
      freshrss/
      minecraft/
      external-dns/
      monitoring/
      cluster-mcp/
      pager/
      proton-local-api/
      svastha-relay/
      svastha-node/
      tracon-node/
scripts/
  validate.sh                # Renders the manifests and runs the checks CI requires
.github/workflows/           # CI: manifest validation (required on main), scheduled Renovate
.sops.yaml                   # SOPS rules — which files to encrypt, with which age key
renovate.json                # Renovate config for dependency PRs
```

Flux reconciliation order: `infrastructure` → `apps` (enforced via `dependsOn`). Infrastructure has `wait: true` so all operators and CRDs are ready before apps are applied.

## Validation

`scripts/validate.sh` renders what Flux applies and fails if any Secret is not SOPS-encrypted, if a SOPS file holds more than one document (Flux decrypts objects one at a time), if an object doesn't match its schema (`kubeconform -strict`), or if a workload fails `kube-linter` (`.kube-linter.yaml`, which also requires every pod to be selected by a NetworkPolicy). The `validate` workflow runs it on every pull request and on `main`; the `main` ruleset requires it, and Renovate automerges minor and patch updates only once it passes. An object that can't meet a lint check carries an `ignore-check.kube-linter.io/<check>` annotation saying why. Run it locally with `kustomize`, `kubeconform`, `kube-linter` and `yq` on PATH. The workflow pins those tools by version and checksum, so they are bumped by hand.

Nothing in CI talks to the cluster: the DOKS control plane firewall admits no outside address (see [Kubernetes API](#kubernetes-api)). Flux fetches `main` every 5 minutes (a patch in `flux-system/kustomization.yaml`); `flux reconcile source git flux-system` through the tunnel applies a merge immediately.

## Secrets management (SOPS + age)

All `secret.yaml` files in this repo are encrypted with [SOPS](https://github.com/getsops/sops) using an [age](https://github.com/FiloSottile/age) key. Only the `stringData`/`data` fields are encrypted — the rest of the file is plain YAML.

### Key location
- **Private key**: `~/.config/sops/age/keys.txt` — back this up (password manager, etc.). It is not in this repo. Losing it means losing the ability to decrypt secrets.
- **Public key**: `age1m06mlc98kyfx0ewtrmjezlgca2zvfp0qtdc6apeum9w387mdqc2qkkd0a2` (in `.sops.yaml`)

### Working with secrets
```bash
# Decrypt and view
sops -d kubernetes/apps/production/<app>/secret.yaml

# Edit a secret (opens decrypted in $EDITOR, re-encrypts on save)
sops kubernetes/apps/production/<app>/secret.yaml

# Create a new secret — write plain YAML, then encrypt in place
sops --encrypt --in-place kubernetes/apps/some-app/secret.yaml
```

The `.sops.yaml` at the repo root configures SOPS to automatically use the age key for any file matching `kubernetes/.*secret\.yaml$`.

### Flux decryption
The age private key is loaded into the cluster as a secret that Flux uses to decrypt at apply time:
```bash
kubectl create secret generic sops-age \
  --namespace=flux-system \
  --from-file=age.agekey=$HOME/.config/sops/age/keys.txt
```
This secret must exist before Flux can apply any app that has encrypted secrets.

## Backups
VolSync backs every stateful volume up to the `homelab` R2 bucket with restic, one repository per volume under `volsync/<namespace>/<pvc>`. Restic snapshots are complete point-in-time copies, but chunks are deduplicated, so a run reads only changed files and uploads only new data; a run on an idle volume costs a metadata scan.

Each app's `backup.yaml` holds its ReplicationSource and a `volsync-mover` NetworkPolicy (DNS and 443 out, nothing in); `volsync-secret.yaml` (Immich: one file per volume, since SOPS signs a whole file and Flux decrypts each object on its own) holds the repository URL, the R2 key and the restic password.

| Volume | Schedule (UTC) | Copy | Keeps |
|---|---|---|---|
| `minecraft/hearth-data` | every 6 h at :05 | Direct | 4 six-hourly, 7 daily, 4 weekly |
| `immich/immich-library` | every 6 h at :15 | Direct | 7 daily, 4 weekly, 6 monthly |
| `svastha/svastha-relay-data-v2`, `svastha-node/svastha-node-identity` | every 6 h at :30 and :35 | Direct | 4 six-hourly, 7 daily, 4 weekly, 6 monthly |
| `pager`, `freshrss`, `tracon-node` | daily, staggered 03:20 to 03:45 | Snapshot | 7 daily, 4 weekly, 6 monthly |
| `immich/immich-postgres-data-v2` | daily 03:30, after Immich's own 02:00 dump into the library | Snapshot | 7 daily, 4 weekly |

Not backed up: Prometheus', Loki's and Grafana's volumes in `monitoring` (losing metrics history on a move is acceptable; a dashboard made in Grafana's UI and worth keeping should be exported into a ConfigMap), `proton-local-api/ledger-intake-data` (rebuilt by the next pass), and `proton-local-api/proton-local-api-data` (Proton rotates the refresh token on use, so a restored session would not work, and the session is kept out of R2 on purpose; losing it means signing in again).

- **Consistency**: a `Snapshot` run snapshots the volume (VolumeSnapshotClass `do-block-storage`), backs up a clone of the snapshot and deletes both, so the copy is crash-consistent and the app keeps running. DigitalOcean bills the snapshot and the clone at least $0.01 each however briefly they exist, so every such run costs about $0.02 (hourly runs on seven volumes came to about $3 a day). A `Direct` run makes neither: the mover mounts the live volume on the app's node (VolSync copies the app pod's node and tolerations), so it costs nothing per run but reads files while the app may be writing them. Direct is for volumes where that is safe: write-once media, files replaced whole by rename, and a Minecraft world that is complete on disk whenever the server sleeps. Databases stay on Snapshot: SQLite (pager, FreshRSS, tracon) and Postgres can restore corrupt from a live copy, so those run once a day. Restic's 1Gi cache uses `do-block-storage`, not the retain class, so it doesn't outlive its source. Each run attaches extra volumes to the node, which is why the schedules are staggered (a DOKS node takes 15). With a single worker node a Direct mover always shares the app's node; with more, a pod rescheduled onto another node while a mover holds its volume waits for the run to finish.
- **Permissions**: in `restricted` namespaces the mover runs as the app's own user, with `fsGroup` and `OnRootMismatch` so the cache volume is writable without a recursive chown of the data. `immich` and `freshrss` (baseline, root-owned files) allow privileged movers through a namespace annotation: root with DAC_OVERRIDE, CHOWN and FOWNER, which baseline permits.
- **Pruning**: `forget` applies the retention after every run; `prune`, which repacks R2 data, runs every 7 days.

Status: `kubectl get replicationsources -A` shows each source's last sync, its duration and the next one; a failed run leaves the mover's log in `.status.latestMoverStatus`.

To browse a repository from a workstation (needs `restic`):
```bash
eval "$(sops -d kubernetes/apps/base/pager/volsync-secret.yaml |
  yq '.stringData | to_entries | .[] | "export " + .key + "=" + (.value | @sh)')"
restic snapshots
restic ls latest
```

Outside this repo: the `homelab` R2 bucket (no public access) and its R2 API token (Object Read & Write on that bucket only). The restic password is in every `volsync-secret.yaml` and, since those need the age key to read, also in Bitwarden ("homelab k8s volsync restic password", next to the age key). Without the password the backups can't be read.

### Restoring a cluster

Each backed-up app has a `restore/` Kustomize Component. It adds a ReplicationDestination per volume (a one-time manual trigger, `restore-once`) and patches `dataSourceRef` onto the app's claim. VolSync's volume populator restores the newest snapshot and only then binds the claim, so the app's pods wait in Pending until their data is in place. `scripts/validate.sh` renders every component and fails if a ReplicationSource has no matching restore.

Only a cluster whose claims don't exist yet may apply the components. Kubernetes won't add `dataSourceRef` to an existing claim, and won't remove it later either, so a cluster that was built from backups keeps its components for good. The production overlay has listed them since the ams3 cluster was built from backups; the nyc1 cluster had Flux suspended before that revision and never applied it.

To move to a new cluster, or rebuild one:

1. **Stop writes in the old cluster** if it is still running: `flux suspend kustomization apps`, scale every app to zero, then take a final backup of each volume and wait for it to finish:
   ```bash
   kubectl -n pager patch replicationsource pager-data --type merge \
     -p '{"spec":{"trigger":{"manual":"final"}}}'
   kubectl get replicationsources -A -o custom-columns=NS:.metadata.namespace,NAME:.metadata.name,DONE:.status.lastManualSync
   ```
   A manual trigger also stops the schedule, so nothing newer lands in R2 afterwards. Stopping the old apps matters beyond the data: the tunnel credentials would load-balance across both clusters, and two external-dns instances would fight over the records.
2. **Build the new cluster** (see [Cluster rebuild procedure](#cluster-rebuild-procedure)). The production overlay already lists each app's `restore` component next to its base. The restores start as soon as Flux applies the apps.
3. **Watch the restores.** `kubectl get replicationdestinations -A` shows each one's last sync; `kubectl get pvc -A` shows the claims binding as they finish. In the 2026-11-02 drill most volumes took under a minute, `tracon-state` about 3 minutes and `immich-library` (60 GiB) about 14.

Things learned in that drill:

- **An app that starts on an empty claim poisons `latest`.** Its next backup becomes the newest snapshot, and a later restore brings back the empty volume. The older snapshots are still there under the retention policy; restore one with `restoreAsOf` on the ReplicationDestination. The validate check exists to keep a volume from being left out.
- **Restore memory grows with file count.** `tracon-state` (510k files) was OOM-killed at 512Mi and peaked at about 1.4Gi, so its ReplicationDestination allows 2Gi. The backup still fits in 512Mi.
- **A killed or deleted mover leaves stale restic locks**, and the next backup fails at `forget` with "repository is already locked". restic doesn't expire them on its own. Set `spec.restic.unlock` on the ReplicationSource to any new value (a timestamp will do) and the next run unlocks first, or run `restic unlock` from a workstation. Don't run `restic check` against a repository while a mover is using it: it takes an exclusive lock.
- **DO's CSI driver can stall a quick re-attach.** A mover retried right after a failure waited 12 minutes on `mkfs` errors ("device does not exist") before the volume came up on its own. Allow for it before calling a restore stuck.
- **Unprivileged restores can't restore root ownership.** In `restricted` namespaces the mover runs as the app's user, so a file the snapshot has as root comes back owned by the app (group and mode are kept). It only affects a few files under `tracon-node`'s `tracon-harness-state`. `immich` and `freshrss` use privileged movers and restore ownership exactly.
- **Each ReplicationDestination keeps the VolumeSnapshot it restored from** for as long as it exists. That is about 70 GiB of DO snapshots, billed monthly. Deleting a ReplicationDestination doesn't help: Flux recreates it, and it then restores again into a new snapshot (the bound claim is untouched).

### Moving a volume to a smaller one

DigitalOcean volumes can't shrink, and a claim's `dataSourceRef` can't change, so a volume moves to a new claim filled from its backup. Two changes, both through Flux:

1. Scale the app to zero and set its ReplicationSource's trigger to `manual: <any value>`. That takes a final backup and stops the schedule; wait for the value to show in `.status.lastManualSync`.
2. From `main` after the first has merged (a branch stacked on it would keep the zero replicas through a squash merge): rename the claim and its ReplicationDestination (`<name>-v2`, with the new size as both the claim's request and the destination's `capacity`), point the workload and the ReplicationSource's `sourcePVC` at the new name, and restore the replicas and the schedule. The ReplicationSource keeps its name and repository. Flux prunes the old claim and destination; the new destination restores once and the claim binds when it is filled.

The old volume stays in DigitalOcean (retain class) as the fallback. Once the app is checked, delete its released PersistentVolume and the volume. `freshrss-data-v2`, `svastha-relay-data-v2`, `immich-postgres-data-v2` and `tracon-state-v2` were moved this way on 2026-12-01.

## Cluster rebuild procedure

If the cluster needs to be rebuilt from scratch:

1. **Provision a new DOKS cluster** and recreate what lives on the DigitalOcean side:
   - A `general` pool (`s-4vcpu-8gb`, 1 node) and a `minecraft-premium` pool (`s-4vcpu-8gb-amd`, falling back to `-intel` or plain `s-4vcpu-8gb` if a region lacks it; autoscaled 0 to 1, label and taint `workload=minecraft`, `NoSchedule`).
   - Auto-upgrade off; upgrades are done by hand so a node replacement never surprises a single-node cluster.
   - The control plane firewall, enabled with an empty allowlist. The `k8s` tunnel route needs no change, but each workstation's kubeconfig does: rerun the `set-cluster` command in [Kubernetes API](#kubernetes-api) with the new cluster's hostname. Until Flux has the tunnel running, `kubectl` needs a temporary allowlist entry.
   - The new cluster's tag (`k8s:<cluster id>`) on the `homelab-minecraft` cloud firewall, in place of the old one.

   If the old cluster is still up, follow [Restoring a cluster](#restoring-a-cluster) from its first step: the old apps have to be stopped before Flux starts here.

2. **Restore your age private key** to `~/.config/sops/age/keys.txt`.

3. **Create the SOPS secret** so Flux can decrypt secrets at apply time:
   ```bash
   kubectl create namespace flux-system
   kubectl create secret generic sops-age \
     --namespace=flux-system \
     --from-file=age.agekey=$HOME/.config/sops/age/keys.txt
   ```

4. **Install Flux** from this repo's own manifests. If the old cluster is still reachable, copy its deploy key rather than making a new one:
   ```bash
   kubectl --context=<old> -n flux-system get secret flux-system -o yaml |
     yq 'del(.metadata.uid, .metadata.resourceVersion, .metadata.creationTimestamp, .metadata.managedFields, .metadata.ownerReferences)' |
     kubectl apply -f -
   kubectl apply --server-side -k kubernetes/clusters/production/flux-system
   ```
   The second apply may need running twice: the first creates the CRDs that its GitRepository and Kustomization need. Without the old cluster, `flux bootstrap github --owner=cosmicspork --repository=homelab --branch=main --path=kubernetes/clusters/production` makes a new deploy key instead; it pushes to `main` only if the Flux version differs from `gotk-components.yaml`, which branch protection would refuse, so use the same Flux CLI version.

   Flux will apply everything in order: infrastructure → apps. The tunnel reconnects on its own, since its credentials are in the repo and DNS points at the tunnel, not the cluster.

   The rest of the public edge lives in the Cloudflare account, not this repo: the `homelab` tunnel itself, the proxied DNS records (`cloudflared tunnel route dns`), and the Zero Trust Access applications, policies and service tokens. A cluster rebuild leaves them untouched. If the tunnel was deleted, create a new one, replace `secret.yaml` and the tunnel ID in the cloudflared ConfigMap, and re-run `route dns --overwrite-dns` for each hostname.

5. **Check rollout**:
   ```bash
   flux get all -A
   ```

### Notes on persistent data
The storage class `do-block-storage-retain` means DigitalOcean block volumes are **not deleted** when their PVC is deleted. On a full cluster rebuild the volumes will still exist in your DO account. To reattach them, recreate the PVs and PVCs with the matching volume IDs before Flux applies. If starting fresh, delete the old volumes in the DO console first to avoid orphaned billing. The R2 backups (see Backups) hold a copy of every stateful volume except the buildkit cache, metrics and proton-local-api's session; to fill a fresh cluster's volumes from them instead, follow [Restoring a cluster](#restoring-a-cluster).

## Adding things

### A new application
1. Create `kubernetes/apps/base/<app>/` with namespace + base manifests and a `kustomization.yaml`.
2. Create `kubernetes/apps/production/<app>/` with a `kustomization.yaml` referencing the base, plus any production-specific overlays.
3. Add the app directory to `kubernetes/apps/production/kustomization.yaml`.
4. If the app needs secrets, write a `secret.yaml` and run `sops --encrypt --in-place` before committing.
5. If it has a volume worth keeping, add a `backup.yaml` and `volsync-secret.yaml` like `pager/`'s, with a schedule that doesn't collide with the others, and a `restore/` component like `pager/restore/` (validation fails without one).
6. Add a `networkpolicy.yaml`: a namespace-wide default deny, then what the app needs (see `freshrss/` for the shape). Label the namespace with the strictest Pod Security level the image meets.
7. If the app is public, add a hostname rule to the cloudflared ConfigMap, an egress rule to the app's pod in `cloudflared/networkpolicy.yaml`, run `cloudflared tunnel route dns homelab <host>.0x69.xyz`, and add an Access application in Zero Trust unless the app must be reachable without one.

### A new infrastructure controller
1. Create `kubernetes/infrastructure/controllers/<name>/` with namespace, HelmRepository, HelmRelease, and `kustomization.yaml`.
2. Add the directory to `kubernetes/infrastructure/controllers/kustomization.yaml`.

## Prerequisites (local tooling)

| Tool | Purpose |
|---|---|
| `kubectl` | Cluster access |
| `flux` | Flux CLI |
| `helm` | Chart inspection / manual operations |
| `sops` | Encrypt/decrypt secrets |
| `age` / `age-keygen` | Key generation (one-time setup) |
| `cloudflared` | Tunnel DNS routes (`tunnel route dns`); needs `~/.cloudflared/cert.pem` from `cloudflared tunnel login`. Also the local forwarder to the Kubernetes API (`access tcp`) |

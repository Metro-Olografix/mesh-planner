# Metro Olografix — Mesh Planner

A professional, collaborative **Meshtastic node deployment planner** for the Metro Olografix association. Combines high-fidelity RF propagation modeling with real-time collaboration to build a resilient communication mesh in Abruzzo, Italy.

![Main Map View with Coverage Overlays](docs/coverage-example.png)

## 🚀 Key Features

| Feature | Description |
|---|---|
| **🧪 Coverage Tester** | Public `/try` wizard — anyone can simulate node coverage without signing up. No data stored. |
| **📡 Node Management** | Add, edit, and delete nodes with granular control over RF parameters, height, and equipment. |
| **📈 Deployment Workflow** | Lifecycle management for nodes: `Draft` (private), `Planned`, and `Deployed`. |
| **🌍 RF Propagation** | Per-node **SPLAT!** simulations (ITM model) rendered as GeoTIFF overlays. |
| **🏙️ Auto-Clutter** | **ESA WorldCover 2021** (10 m) land-cover data for automatic obstacle height estimation. |
| **🛣️ Max-SNR Pathfinder** | A→B routing that maximises the bottleneck SNR across the best possible relay hops. |
| **🔄 Collaboration** | Live **Activity Feed** and instant **SSE** synchronisation for all connected members. |
| **🛡️ Auth & Privacy** | OIDC/OAuth2 with PKCE (any provider). Optional public read-only view with coordinate fuzzing. |
| **⚙️ Job Queue** | Asynchronous rendering with progress tracking and one-click global recompute. |

---

## 🛠️ Local Development

**Requirements:** Docker, Docker Compose v2, an OIDC-compliant identity provider.

```bash
cp .env.example .env
# Fill in OIDC_ISSUER, OIDC_CLIENT_ID, POSTGRES_PASSWORD
docker compose up
```

- Frontend (Vite + HMR): `http://localhost:5173`
- Backend API: `http://localhost:8000`

The compose file builds the backend from source and runs the frontend with the Vite dev server. It is **not intended for production** — use the Helm chart below.

---

## ☸️ Production Deployment (Kubernetes / Helm)

Pre-built images are published to GHCR on every push to `main`:
- `ghcr.io/metro-olografix/mesh-planner-backend:latest`
- `ghcr.io/metro-olografix/mesh-planner-frontend:latest`

The Helm chart in `hack/helm/mesh-planner/` deploys the backend, frontend, PostgreSQL, and an nginx Ingress in a single namespace.

**Requirements:** Kubernetes 1.24+, Helm 3.10+, nginx Ingress controller, cert-manager (optional, for TLS).

### 1. Create a values override file

```yaml
# my-values.yaml
postgresql:
  auth:
    password: "your-strong-password"    # required

zitadel:
  domain: https://auth.example.com      # required — OIDC issuer base URL
  clientId: "your-oidc-client-id"       # required

ingress:
  host: mesh.example.com                # required — public hostname
  tls:
    enabled: true
    certManager:
      enabled: true
      clusterIssuer: letsencrypt-prod
```

The images default to `ghcr.io/metro-olografix/mesh-planner-*:latest` — no override needed unless self-hosting images.

### 2. Install

```bash
helm install mesh-planner hack/helm/mesh-planner \
  --namespace mesh-planner --create-namespace \
  --values my-values.yaml
```

### 3. Upgrade

```bash
helm upgrade mesh-planner hack/helm/mesh-planner \
  --namespace mesh-planner \
  --values my-values.yaml
```

> **Upgrade note:** existing deployments with `publicAccess.enabled: true` (`PUBLIC_ACCESS=true`) must set `publicAccess.privacySecret` (`PRIVACY_SECRET`) first, otherwise the chart does not render and the backend does not start. See [Privacy secret](#privacy-secret).

### Key chart values

| Value | Default | Description |
|---|---|---|
| `backend.storage.splatTiles.size` | `10Gi` | Terrain tile cache PVC size |
| `backend.storage.customAssets.enabled` | `false` | Enable PVC for custom logo/favicon |
| `ingress.className` | `nginx` | Ingress class name |
| `backend.trustedProxies` | private ranges | Proxies whose `X-Forwarded-For` is trusted, see [Trusted proxies](#trusted-proxies) |
| `publicAccess.enabled` | `false` | Unauthenticated read-only mode |
| `publicAccess.privacySecret` | — | Coordinate fuzzing key, required when `publicAccess.enabled` is `true` |
| `logLevel` | `INFO` | Backend log verbosity |

> The Ingress is pre-configured with `proxy-buffering: off` and extended timeouts — both required for the SSE stream on `/api/events`.

<details>
<summary>Using a private registry or pinned image tag</summary>

```yaml
# my-values.yaml (additional fields)
imagePullSecrets:
  - name: regcred

backend:
  image:
    registry: your-registry.example.com
    repository: your-org/mesh-planner-backend
    tag: "abc1234"

frontend:
  image:
    registry: your-registry.example.com
    repository: your-org/mesh-planner-frontend
    tag: "abc1234"
```

Create the pull secret beforehand:
```bash
kubectl create secret docker-registry regcred \
  --namespace mesh-planner \
  --docker-server=your-registry.example.com \
  --docker-username=<user> \
  --docker-password=<token>
```

</details>

---

<details>
<summary>🔐 Authentication</summary>

Authentication uses the **OpenID Connect (OIDC) Authorization Code + PKCE** flow and works with any standards-compliant identity provider.

### Setting up your IdP

Create a **Single Page Application** (public client) in your IdP with:
- **Redirect URI**: `https://your-domain/callback`
- **Post-logout redirect URI**: `https://your-domain/`
- **Grant type**: Authorization Code
- **Scopes**: `openid profile email`

No client secret is needed (PKCE public client).

### Zitadel-specific notes
Zitadel places a project resource ID in the JWT `aud` claim rather than the OAuth client ID. Leave `OIDC_AUDIENCE` empty — the backend skips audience verification in this case, relying on signature + issuer + expiry checks instead.

For all other providers (Auth0, Okta, Keycloak), set `OIDC_AUDIENCE` to your API audience or client ID as required by the provider.

</details>

---

<details>
<summary>🌐 Public Read-Only Mode</summary>

When `PUBLIC_ACCESS=true`, unauthenticated visitors can view the map without logging in.

| What they see | What is hidden |
|---|---|
| Node names, statuses, hardware type | Exact coordinates (fuzzed ±500 m) |
| Live SSE updates | Notes, creator identity |
| Activity feed (node names and authors anonymised) | Coverage GeoTIFF overlays |
| — | Coverage job status |
| — | Jobs tab |
| — | Path planner |

Coordinates are fuzzed **server-side** with an offset derived from the node and a secret key, so the real position is never transmitted to unauthenticated clients.

### Privacy secret

`PRIVACY_SECRET` (Helm: `publicAccess.privacySecret`) is the key for the offsets. With `PUBLIC_ACCESS=true` the backend refuses to start if it is shorter than 32 characters. Generate it once and store it with your other secrets:

```bash
openssl rand -hex 32
```

- **Keep it stable.** Changing it moves all public markers, and each change reveals more about the real positions, because the different fuzzed points can be combined.
- **Upgrading** from a version without this setting: deployments with `PUBLIC_ACCESS=true` do not start until it is set, and the public markers move once.

</details>

---

<details>
<summary>🧪 Coverage Tester (/try)</summary>

The `/try` page lets anyone — no account required — simulate LoRa node coverage in a guided 4-step wizard.

| Step | What happens |
|---|---|
| **1. Location** | Click the map to drop a pin anywhere in the world. |
| **2. Device** | Pick from the full hardware catalogue. Recommended devices are highlighted. |
| **3. Setup** | Set antenna height, surrounding environment, and a Fast / Balanced / Long Range preset. |
| **4. Results** | A SPLAT! simulation runs server-side (~10–15 s) and the coverage overlay is displayed. |

Results include a **shareable link** that encodes all settings as URL query parameters — opening it re-runs the simulation automatically.

### Endpoint details

`POST /api/try/simulate` — fully public, no authentication.

| Constraint | Default | Env variable |
|---|---|---|
| Max radius | 3 km | `TRY_MAX_RADIUS_KM` |
| Resolution | Standard (90 m / 3-arcsecond) | — |
| Persistence | None — GeoTIFF returned directly | — |
| Rate limit | 3 / IP / hour | `TRY_RATE_LIMIT_PER_HOUR` |
| Concurrency | 2 simultaneous SPLAT! processes | `TRY_MAX_CONCURRENT` |

> Rate limiting is in-process. For multi-instance deployments, replace the in-memory counter with a shared Redis store.

### Trusted proxies

The rate limit uses the address of the direct peer. `X-Forwarded-For` is only read when that peer is listed in `TRUSTED_PROXIES` (comma-separated IPs/CIDRs). Behind a reverse proxy it must be set, otherwise all visitors share one rate-limit bucket.

Only IPs and strict CIDRs are accepted. `*`, hostnames, and CIDRs with host bits set (`10.0.0.1/8` instead of `10.0.0.0/8`) stop startup with an error.

`TRUSTED_PROXIES` is the only setting that matters here: the image starts uvicorn with `--no-proxy-headers`, so `FORWARDED_ALLOW_IPS` has no effect. Pass the same flag if you start uvicorn yourself.

- **Docker Compose:** leave it empty. The Vite dev server does not add `X-Forwarded-For`, so requests through port 5173 share one bucket either way, and trusting it would let clients send their own header.
- **Helm:** `backend.trustedProxies` defaults to the private ranges `10.0.0.0/8,172.16.0.0/12,192.168.0.0/16`, which suits an in-cluster ingress. Extend it if your pods use another range or a CDN or load balancer adds its own hop.

With the Helm default, **any other pod that can reach the backend directly can choose the address it is rate-limited by**, by sending its own `X-Forwarded-For`. To prevent this:

- **Narrow `backend.trustedProxies`** to the ingress controller's addresses, if they are fixed or in their own range. The cluster's pod CIDR is usually shared by all pods, so narrowing to it does not exclude the others. Also narrow it when visitors have private addresses (LAN/VPN), because those would be treated as proxies.
- **Or restrict access with a NetworkPolicy** (needs a CNI that enforces them), so that only the ingress controller reaches the backend. Adjust the namespaces, the release name and the controller labels to your installation:

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: mesh-planner-backend
  namespace: mesh-planner
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/instance: mesh-planner
      app.kubernetes.io/component: backend
  policyTypes: [Ingress]
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: ingress-nginx
          podSelector:
            matchLabels:
              app.kubernetes.io/name: ingress-nginx
              app.kubernetes.io/component: controller
      ports:
        - port: 8000
```

</details>

---

<details>
<summary>🎨 Custom Branding</summary>

Drop files into the `custom/` directory at the project root to override the default logo and favicon. No rebuild required.

| File | Description |
|---|---|
| `custom/logo.png` (or `.svg`, `.webp`, `.jpg`) | Replaces the 📡 emoji in the navbar |
| `custom/favicon.ico` (or `.png`, `.svg`) | Replaces the browser tab icon |

**Docker Compose:** the `custom/` directory is bind-mounted read-only into the backend container. Replace the files and restart the backend to apply changes.

**Kubernetes:** enable the custom assets PVC in your values file, then copy assets into the pod:
```yaml
backend:
  storage:
    customAssets:
      enabled: true
      size: 50Mi
```
```bash
kubectl cp custom/ mesh-planner/<backend-pod>:/app/custom/
```

</details>

---

<details>
<summary>⚙️ Configuration Reference</summary>

All settings are read from `.env` (Docker Compose) or environment variables injected by Helm.

| Variable | Required | Description |
|---|---|---|
| `POSTGRES_PASSWORD` | ✅ | PostgreSQL database password |
| `OIDC_ISSUER` | ✅ | OIDC provider base URL, e.g. `https://auth.example.com` (no trailing slash) |
| `OIDC_CLIENT_ID` | ✅ | OAuth client ID of the SPA application |
| `OIDC_AUDIENCE` | — | Enforce `aud` claim verification (leave empty for Zitadel) |
| `PUBLIC_ACCESS` | — | `true` to allow unauthenticated read-only access (default: `false`) |
| `PRIVACY_SECRET` | with `PUBLIC_ACCESS` | Key for fuzzing public coordinates, min. 32 characters (`openssl rand -hex 32`). Keep it stable |
| `TRUSTED_PROXIES` | — | Comma-separated proxy IPs/CIDRs whose `X-Forwarded-For` is trusted for the `/try` rate limit (default: empty, use the direct peer) |
| `CORS_ORIGINS` | — | Comma-separated allowed origins (default: `http://localhost:5173`) |
| `LOG_LEVEL` | — | `DEBUG` / `INFO` / `WARNING` / `ERROR` (default: `INFO`) |
| `SPLAT_PATH` | — | Path to SPLAT! binaries (default: `/app`) |
| `TILE_CACHE_DIR` | — | Terrain tile cache directory (default: `/app/.splat_tiles`) |
| `TILE_CACHE_GB` | — | Maximum terrain tile cache size in GB (default: `2.0`) |
| `TRY_RATE_LIMIT_PER_HOUR` | — | Max `/try` simulations per IP per hour (default: `3`) |
| `TRY_MAX_RADIUS_KM` | — | Coverage radius cap for `/try` simulations in km (default: `3.0`) |
| `TRY_MAX_CONCURRENT` | — | Max simultaneous SPLAT! processes on `/try` (default: `2`) |

</details>

---

<details>
<summary>🏗️ Architecture & How It Works</summary>

```mermaid
graph TD
    UI[Vue 3 · Pinia · Leaflet] <-->|REST + SSE| API[FastAPI Backend]
    API <-->|SQL| DB[(PostgreSQL)]
    API -->|Spawn| SPLAT[SPLAT! Binary]
    SPLAT <-->|Local Cache| SDF[.SDF Terrain Tiles]
    SDF <-->|Fetch| AWS[AWS Open Data S3]
    API -->|Fetch| ESA[ESA WorldCover S3]
```

![Node Configuration and Path Planning](docs/path-planner-example.png)

### Deployment Lifecycle & Privacy
1. **Draft**: Private to the creator. Experiment with locations without cluttering the map.
2. **Planned**: Shared with all members. Used for proposing new node sites and coordinating hardware.
3. **Deployed**: Marked as live. These nodes are used by the Path Planner as potential mesh relays.

### RF Propagation Model (SPLAT! + ITM)
Uses the **Irregular Terrain Model (ITM / Longley-Rice)** — path loss over irregular terrain, accounting for diffraction, ground reflections, and atmospheric bending.
- **Model**: `olditm` (Standard ITM, preferred for Meshtastic frequencies).
- **Link budget**: Transmit power plus both antenna gains, minus path loss. Coverage maps assume a 2 dBi receiver; the Path Planner uses each node's own gain.
- **Displayed area**: Where a device with the node's own sensitivity would hear it. The stored raster reaches lower (−150 dBm), so the Path Planner also finds links to more sensitive receivers.
- **Auto-Invalidation**: If any RF-relevant field (lat, lon, hardware, antenna height, etc.) changes, the coverage cache is automatically marked stale and requires a re-run.

### Intelligent Clutter Modeling
When a node's environment is set to `auto`, the backend queries **ESA WorldCover 2021** Cloud-Optimized GeoTIFFs on S3, sampling the 10 m land-cover class and applying realistic ground clutter offsets.

### Path Planning Algorithm
Finds the path where the **worst-case SNR** among all hops is as high as possible:
- **Bidirectional Validation**: For every hop A→B, checks that B can also reach A.
- **Dijkstra Optimization**: Maximises the bottleneck link quality.
- **Friis Penalty**: Free-space hops (no SPLAT data) receive a **15 dB penalty** to prefer terrain-verified paths.

</details>

---

<details>
<summary>🗃️ Database Migrations</summary>

Schema changes are managed with **Alembic**. Migrations run automatically on startup (`alembic upgrade head`).

**Create a new migration** after modifying SQLAlchemy models:
```bash
docker compose exec backend alembic revision --autogenerate -m "description"
```

**Inspect migrations:**
```bash
docker compose exec backend alembic upgrade head   # apply all pending
docker compose exec backend alembic current        # show current revision
docker compose exec backend alembic history        # list all revisions
```

**Coverage after upgrading to 0004:** stored coverage maps use an older signal scale and are discarded. Each one is computed again when it is next requested, or all at once with `POST /api/coverage/recompute_all`.

**Existing deployments** upgrading from a pre-Alembic version should stamp the database first:
```bash
docker compose exec backend alembic stamp head
```

On Kubernetes:
```bash
kubectl exec -n mesh-planner deploy/mesh-planner-backend -- alembic upgrade head
```

</details>

---

<details>
<summary>🔄 CI/CD</summary>

A GitHub Actions pipeline (`.github/workflows/ci.yml`) runs on every push and pull request to `main`:

| Job | Trigger | Description |
|---|---|---|
| **lint** | push + PR | `ruff check` and `ruff format --check` on `backend/` |
| **test** | push + PR | `pytest` against a PostgreSQL service container |
| **docker-build** | PR only | Validates both Dockerfiles build successfully |
| **docker-publish** | push to `main` | Builds and pushes images to GHCR |

Published images:
- `ghcr.io/metro-olografix/mesh-planner-backend:<sha>` / `:latest`
- `ghcr.io/metro-olografix/mesh-planner-frontend:<sha>` / `:latest`

</details>

---

<details>
<summary>📻 LoRa Presets & Hardware</summary>

The planner calculates the thermal noise floor as: `−174 dBm + 10·log₁₀(BW_Hz) + NF_dB`.

| Preset | SF | BW (kHz) | Floor (dBm) | Min SNR (dB) |
|---|---|---|---|---|
| SHORT_FAST | 7 | 500 | −114 | -7.5 |
| SHORT_SLOW | 8 | 250 | −120 | -10.0 |
| **MEDIUM_FAST** | **9** | **250** | **−121** | **-12.5** |
| MEDIUM_SLOW | 10 | 250 | −121 | -15.0 |
| LONG_FAST | 11 | 250 | −121 | -17.5 |
| LONG_SLOW | 12 | 125 | −124 | -20.0 |
| VERY_LONG_SLOW | 12 | 125 | −124 | -20.0 |

The hardware database contains optimised parameters for over **28 devices**, including **LilyGo** (T-Beam, T-Echo, T-Deck), **Heltec**, **RAKwireless**, and **Seeed Studio**. Custom antenna gains can be set per-node to override hardware defaults.

</details>

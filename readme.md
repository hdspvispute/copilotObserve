# Copilot Observe — GitHub Copilot metrics → Prometheus → Grafana

A small, production-friendly pipeline that collects **GitHub Copilot org metrics** and turns them into **Prometheus** time-series you can explore in **Grafana**.

> Key points
>
> * **Multi-org** with **per-org PATs** (one org can fail without breaking others)
> * **Clean metrics** (no `_daily` suffix, no `date` label; Prometheus builds history)
> * **Immediate visibility** (forced flush + fast export interval)
> * **Persisted data** (Prometheus + Grafana volumes under `./data/*`)

---

## Contents

* [Architecture](#architecture)
* [How it works](#how-it-works)
* [Requirements](#requirements)
* [Quick start](#quick-start)
* [Config: .env](#config-env)

  * [Token precedence](#token-precedence)
  * [PAT scopes & SSO](#pat-scopes--sso)
* [Verify the pipeline](#verify-the-pipeline)
* [Grafana dashboard](#grafana-dashboard)
* [Metrics catalog](#metrics-catalog)
* [PromQL cheatsheet](#promql-cheatsheet)
* [Troubleshooting](#troubleshooting)
* [Data retention & backups](#data-retention--backups)
* [Production tips](#production-tips)
* [Repository layout](#repository-layout)
* [Changelog](#changelog)

---

## Architecture

```
GitHub (Copilot Metrics API) ───────────────┐
  (HTTPS; PAT per org)                      │
                                            ▼
[ copilot-bridge ]  (Python) ── OTLP/HTTP ─▶[ otel-collector ]
   - polls orgs                              │ exposes /metrics for Prometheus
   - emits metrics                           ▼
                                            [ prometheus ]
                                              - scrapes /metrics
                                              - stores time-series
                                              ▼
                                            [ grafana ]
                                              - dashboards over PromQL
```

**Ports (localhost):**

* `4318` — OTLP/HTTP in (Collector)
* `9464` — Prometheus exposition `/metrics` (Collector → Prometheus)
* `9090` — Prometheus UI (bound to `127.0.0.1`)
* `3000` — Grafana UI (bound to `127.0.0.1`)

---

## How it works

1. **copilot-bridge** polls GitHub’s Copilot metrics for each org you configure, computes friendly metrics (acceptance rates, lines suggested/accepted, etc.), and sends them to the OTel Collector.
2. **otel-collector** translates OTLP into Prometheus format at `/metrics`.
3. **prometheus** scrapes `/metrics` and persists the samples to disk.
4. **grafana** reads from Prometheus and renders dashboards. A ready-made dashboard JSON is included.

If one org fails (e.g., token 401), its error is **isolated**—other orgs still export and your dashboard continues to show data for them.

---

## Requirements

* Docker Desktop (Windows/macOS/Linux)
* (Optional) PowerShell or bash for the quick commands below
* GitHub **Personal Access Tokens** (PATs) with access to the Copilot Metrics API for each org you want to observe

---

## Quick start

```powershell
# 1) Copy .env.example → .env and fill your orgs + tokens
cp .env.example .env

# 2) Build & start everything
docker compose up -d --build

# 3) Watch the bridge
docker compose logs -f copilot-bridge
# Expect: [OK] exported <N> points from orgs [your-org:<N>]

# 4) Verify metrics landing in the collector
curl http://localhost:9464/metrics | Select-String -Pattern "copilot_"

# 5) Prometheus UI
# open http://localhost:9090 and run: {__name__=~"copilot_.*"}

# 6) Grafana UI (admin / admin by default)
# open http://localhost:3000
# Import the provided dashboard: copilot_grafana_dashboard.json
```

> Tip: The bridge pushes a sample **immediately after each poll** (force-flush) and the OTel SDK also exports about every **10s** by default (via `.env`), so you shouldn’t see a long empty `/metrics` on startup.

---

## Config: .env

The project reads configuration from `.env`. The most important variables:

```ini
# Either list orgs explicitly...
COPILOT_ORGS=hitachi-caai,hitachi-genai

# ...or derive them from GITHUB_CREDS
GITHUB_CREDS='[
  {"COPILOT_ORG":"hitachi-caai","GITHUB_TOKEN":"ghp_xxx"},
  {"COPILOT_ORG":"hitachi-genai","GITHUB_TOKEN":"ghp_yyy"}
]'   # MUST be one line. You can wrap the whole JSON in single quotes.

# Optional fallback patterns (used only if not found in GITHUB_CREDS):
# GITHUB_TOKEN_HITACHI_CAAI=...     # per-org env var
# GITHUB_TOKENS=orgA=patA;orgB=patB # mapping string
# GITHUB_TOKEN=ghp_global            # global fallback

# Poller & exporter
POLL_INTERVAL_SEC=900
DAYS_BACK=30
REQUEST_TIMEOUT_SEC=60
OTLP_ENDPOINT=http://otel-collector:4318

# Faster exports from SDK → Collector
OTEL_EXPORT_INTERVAL_MS=10000
OTEL_EXPORT_TIMEOUT_MS=30000
```

### Token precedence

When resolving a token for an org, the bridge tries in this order:

1. **GITHUB\_CREDS** (per-org entry in the JSON array)
2. **GITHUB\_TOKEN\_\<ORG\_SLUG>** (e.g., `GITHUB_TOKEN_HITACHI_GENAI`)
3. **GITHUB\_TOKENS** mapping string (`orgA=patA;orgB=patB`)
4. **GITHUB\_TOKEN** (global fallback)

If an org has no token → it’s **skipped** (others still export).

### PAT scopes & SSO

* If your PAT is **fine-grained**, ensure the **Resource owner** includes the target org and the token has permissions for Copilot metrics (org-level).
* If your PAT is **classic**, ensure it’s **authorized for SSO** for that org and at minimum has `read:org`. (Your enterprise may impose additional org policies.)
* If the token lacks permission, the bridge logs `HTTP 401/403` for that org only.

---

## Verify the pipeline

### 1) Bridge logs

```powershell
docker compose logs -f copilot-bridge
# [OK] exported 41 points from orgs [hitachi-caai:41] ...
# [WARN] pull hitachi-genai: HTTP 401 - ...
```

### 2) Collector endpoint

```powershell
curl http://localhost:9464/metrics | Select-String -Pattern "copilot_"
# copilot_active_users{org="hitachi-caai"} 4
# copilot_ide_code_suggestions{org="hitachi-caai",editor="vscode",language="python"} 10
```

### 3) Prometheus UI

Open `http://localhost:9090` and try:

```
{__name__=~"copilot_.*"}
sum by (org) (copilot_active_users)
```

### 4) Grafana UI

Open `http://localhost:3000` (admin/admin). Import **copilot\_grafana\_dashboard.json** and set:

* **Time range**: *Last 30 days*
* **Org**: *All* (or a specific org)

---

## Grafana dashboard

The bundled JSON (“**Copilot Overview (compat)**”) includes:

* **Adoption**: Active users, Engaged users, Engagement rate
* **Completions**: Suggestions, Acceptances, Acceptance rate, Lines suggested vs accepted
* **Breakdowns**: by **language**, **editor**, **model** (custom flag)
* **Chat**: IDE chats (turns/actions), GitHub.com chats, PR summaries

The variable **`$org`** is multi-select and defaults to **All** (`.*`). The dashboard uses regex PromQL so it works whether you later rename metrics (e.g., reintroduce `_daily`)—but the current exporter uses **clean names**.

---

## Metrics catalog

All metrics are exported as **gauges** with the labels shown.

| Metric                                | Labels                                                  | Meaning                                                |
| ------------------------------------- | ------------------------------------------------------- | ------------------------------------------------------ |
| `copilot_active_users`                | `org`                                                   | Daily active users (latest day)                        |
| `copilot_engaged_users`               | `org`                                                   | Daily engaged users (latest day)                       |
| `copilot_ide_acceptance_rate`         | `org`                                                   | Aggregate acceptance rate (%) derived from completions |
| `copilot_ide_code_suggestions`        | `org`, `editor`, `model`, `is_custom_model`, `language` | Count of suggestions (latest day)                      |
| `copilot_ide_code_acceptances`        | same                                                    | Count of accepted suggestions                          |
| `copilot_ide_code_lines_suggested`    | same                                                    | Lines suggested                                        |
| `copilot_ide_code_lines_accepted`     | same                                                    | Lines accepted                                         |
| `copilot_ide_engaged_users`           | `org`, `editor`                                         | Engaged users per editor                               |
| `copilot_ide_chat_chats`              | `org`, `editor`, `model`, `is_custom_model`             | IDE chat conversations (or turns in legacy mapping)    |
| `copilot_ide_chat_insertions`         | same                                                    | “Accept into code” via insertion events                |
| `copilot_ide_chat_copies`             | same                                                    | “Accept into code” via copy events                     |
| `copilot_ide_chat_engaged_users`      | same                                                    | Chat engaged users (IDE)                               |
| `copilot_dotcom_chat_chats`           | `org`, `model`, `is_custom_model`                       | GitHub.com chat conversations                          |
| `copilot_dotcom_chat_engaged_users`   | same                                                    | Engaged users in dotcom chat                           |
| `copilot_dotcom_pr_summaries_created` | `org`, `model`, `is_custom_model`                       | PR summaries created (dotcom)                          |

> **Cardinality note:** We intentionally **don’t** include repository in labels for PR summaries to keep series count small. Add only if you need repo-level panels.

---

## PromQL cheatsheet

* Active users (per org):
  `sum by (org) (copilot_active_users)`
* Engagement rate (%):
  `100 * sum(copilot_engaged_users) / sum(copilot_active_users)`
* Acceptance rate by language (%):
  `100 * sum by (language) (copilot_ide_code_acceptances) / sum by (language) (copilot_ide_code_suggestions)`
* “Accepted into code” (IDE chat):
  `sum(copilot_ide_chat_insertions + copilot_ide_chat_copies)`
* Top languages by acceptances:
  `topk(5, sum by (language) (copilot_ide_code_acceptances))`

---

## Troubleshooting

**Dashboard shows no data**

* Check bridge logs for a fresh `[OK] exported …` line. If all orgs failed, you’ll see a warning.
* Check collector: `curl http://localhost:9464/metrics | Select-String -Pattern "copilot_"`
  If empty, the exporter hasn’t flushed yet (give it \~10s) or all orgs failed.
* Prometheus UI: `{__name__=~"copilot_.*"}` should list series.

**One org fails (401/403)**

* That org’s PAT lacks access/SSO to the Copilot metrics. Fix PAT scopes or authorize SSO. Other orgs continue to export.

**`.env` JSON parse errors**

* Keep `GITHUB_CREDS` **on one line**; wrap the whole JSON in **single quotes** if needed to avoid escaping quotes on Windows.

**Old `_daily` metrics still appear**

* Those were from the old image; after rebuilding with this exporter, they’ll disappear as new samples replace the scrape.

**Grafana shows gaps**

* Prometheus doesn’t backfill during downtime—gaps are expected if the stack was stopped. History before/after is preserved on disk.

---

## Data retention & backups

* **Prometheus data** on disk: `./data/prometheus`
  Configure retention (time or size) in `docker-compose.yml`, e.g.:

  ```yaml
  command:
    - '--storage.tsdb.retention.time=90d'
    # or '--storage.tsdb.retention.size=5GB'
  ```
* **Grafana state** on disk: `./data/grafana` (includes `grafana.db` with dashboards/users)
* Backup: zip/copy those two folders. Avoid `docker compose down -v` if you want to keep data.

---

## Production tips

* Keep Prometheus and Grafana bound to localhost or behind a reverse proxy/VPN.
* Change Grafana admin password; consider disabling anonymous access.
* Treat PATs as secrets; rotate regularly.
* Consider **remote\_write** to a long-term store (Thanos, Cortex, VictoriaMetrics) for multi-month/years retention.
* Keep labels tight (avoid repo-level labels unless truly needed).

---

## Repository layout

```
.
├── copilot_bridge/
│   ├── bridge.py                # exporter (multi-org, fault-tolerant, fast flush)
│   ├── requirements.txt
│   └── Dockerfile
├── otel-collector-config.yaml   # OTLP receiver → Prometheus exporter (no namespace)
├── prometheus.yml               # scrapes collector :9464
├── docker-compose.yml           # brings up the full stack
├── copilot_grafana_dashboard.json  # ready-to-import dashboard (compat)
├── .env.example                 # configuration template
└── data/
    ├── grafana/                 # Grafana state (persisted)
    └── prometheus/              # Prometheus TSDB (persisted)
```

---

## Changelog

* **v0.3**

  * Per-org token resolution & precedence
  * Fault-tolerant polling (one org can fail; others still export)
  * Clean metric names (no `_daily`, no `date` label)
  * Extended metrics: lines suggested/accepted, IDE & dotcom chat, PR summaries
  * Fast visibility (OTLP export interval + force flush)
  * Ready-made compat Grafana dashboard

---

### License

This repository currently has no license declared. Add one if you plan to share or distribute.


docker compose down
docker compose build --no-cache copilot-bridge
docker compose up -d
docker compose logs -f copilot-bridge#   c o p i l o t O b s e r v e  
 #   c o p i l o t O b s e r v e  
 
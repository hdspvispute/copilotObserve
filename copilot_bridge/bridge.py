import os, re, json, time, threading, requests
from collections import Counter
from datetime import datetime, timedelta, timezone
from dateutil.parser import isoparse

from opentelemetry import metrics
from opentelemetry.metrics import Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

# ----------------- Config -----------------
GLOBAL_TOKEN  = os.getenv("GITHUB_TOKEN", "").strip()
OTLP_ENDPOINT = os.getenv("OTLP_ENDPOINT", "http://localhost:4318").strip()
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL_SEC", "900"))
DAYS_BACK     = int(os.getenv("DAYS_BACK", "30"))
REQ_TIMEOUT   = int(os.getenv("REQUEST_TIMEOUT_SEC", "60"))
EXPORT_INTERVAL_MS = int(os.getenv("OTEL_EXPORT_INTERVAL_MS", "10000"))
EXPORT_TIMEOUT_MS  = int(os.getenv("OTEL_EXPORT_TIMEOUT_MS", "30000"))

# Parse GITHUB_CREDS JSON: [{"COPILOT_ORG":"slug","GITHUB_TOKEN":"pat"}, ...]
CREDS_MAP = {}
_raw_creds = os.getenv("GITHUB_CREDS", "").strip()
if len(_raw_creds) >= 2 and _raw_creds[0] == _raw_creds[-1] and _raw_creds[0] in ("'", '"'):
    _raw_creds = _raw_creds[1:-1]
if _raw_creds:
    try:
        arr = json.loads(_raw_creds)
        if isinstance(arr, dict):
            arr = [arr]
        if isinstance(arr, list):
            for obj in arr:
                if not isinstance(obj, dict):
                    continue
                org = (obj.get("COPILOT_ORG") or obj.get("org") or obj.get("ORG") or "").strip()
                tok = (obj.get("GITHUB_TOKEN") or obj.get("token") or obj.get("PAT") or "").strip()
                if org and tok:
                    CREDS_MAP[org] = tok
    except Exception as e:
        print(f"[WARN] Failed to parse GITHUB_CREDS JSON: {e}")

# Optional mapping string fallback: GITHUB_TOKENS="org1=tok1;org2=tok2"
TOK_MAP = {}
_raw_map = os.getenv("GITHUB_TOKENS", "").strip()
if _raw_map:
    for pair in re.split(r"[;,]", _raw_map):
        if "=" in pair:
            k, v = pair.split("=", 1)
            k, v = k.strip(), v.strip()
            if k and v:
                TOK_MAP[k] = v

def _slug_env_key(org: str) -> str:
    return "GITHUB_TOKEN_" + re.sub(r"[^A-Za-z0-9]", "_", org).upper()

_env_orgs = [o.strip() for o in os.getenv("COPILOT_ORGS", "").split(",") if o.strip()]
ORGS = _env_orgs if _env_orgs else sorted(CREDS_MAP.keys())
if not ORGS:
    raise SystemExit("No orgs to poll. Set COPILOT_ORGS or provide orgs via GITHUB_CREDS.")

def token_for_org(org: str) -> str:
    t = CREDS_MAP.get(org, "").strip()
    if t: return t
    t = os.getenv(_slug_env_key(org), "").strip()
    if t: return t
    t = TOK_MAP.get(org, "").strip()
    if t: return t
    return GLOBAL_TOKEN

_missing = [o for o in ORGS if not token_for_org(o)]
if _missing:
    src = " (no GLOBAL fallback set)" if not GLOBAL_TOKEN else ""
    print("[WARN] No token found for org(s):", ", ".join(_missing) + src)

# ------------- OpenTelemetry setup -------------
resource = Resource.create({"service.name": "copilot-bridge", "deployment.env": "local"})
reader   = PeriodicExportingMetricReader(
    OTLPMetricExporter(endpoint=f"{OTLP_ENDPOINT}/v1/metrics"),
    export_interval_millis=EXPORT_INTERVAL_MS,
    export_timeout_millis=EXPORT_TIMEOUT_MS,
)
provider = MeterProvider(resource=resource, metric_readers=[reader])
metrics.set_meter_provider(provider)
meter = metrics.get_meter("copilot.bridge")

LATEST = {"asof": None, "series": []}

def _first(*vals, default="unknown"):
    for v in vals:
        if isinstance(v, str) and v.strip():
            return v.strip()
    return default

def _acc_rate(day):
    s = a = 0
    ide = (day.get("copilot_ide_code_completions") or {})
    for ed in (ide.get("editors") or []):
        for m in (ed.get("models") or []):
            for lang in (m.get("languages") or []):
                s += int(lang.get("total_code_suggestions", 0))
                a += int(lang.get("total_code_acceptances", 0))
    return (a / s * 100.0) if s else 0.0

def pull_org(org, since, until, token):
    if not token:
        raise ValueError(f"No token available for org '{org}'")
    r = requests.get(
        f"https://api.github.com/orgs/{org}/copilot/metrics",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "copilot-bridge/0.3 (+https://example.local/ams/copilot-observe)"
        },
        params={"since": since.isoformat(), "until": until.isoformat()},
        timeout=REQ_TIMEOUT,
    )
    r.raise_for_status()
    data = r.json() or []
    if not data:
        return []

    last = sorted(data, key=lambda d: isoparse(d["date"]))[-1]
    out = []

    # ---- Top-level users
    out += [
        {"metric": "copilot_active_users",        "value": float(last.get("total_active_users", 0)),   "attrs": {"org": org}},
        {"metric": "copilot_engaged_users",       "value": float(last.get("total_engaged_users", 0)),  "attrs": {"org": org}},
        {"metric": "copilot_ide_acceptance_rate", "value": _acc_rate(last),                            "attrs": {"org": org}},
    ]

    # ---- IDE code completions (by editor/model/language)
    ide_cc = (last.get("copilot_ide_code_completions") or {})
    for ed in (ide_cc.get("editors") or []):
        editor = _first(ed.get("name"), ed.get("editor"))
        for m in (ed.get("models") or []):
            model = _first(m.get("name"), m.get("model"))
            is_custom = str(bool(m.get("is_custom_model", False))).lower()
            for lang in (m.get("languages") or []):
                L  = _first(lang.get("name"), lang.get("language"))
                s  = float(lang.get("total_code_suggestions", 0))
                a  = float(lang.get("total_code_acceptances", 0))
                ls = float(lang.get("total_code_lines_suggested", 0))
                la = float(lang.get("total_code_lines_accepted", 0))
                attrs = {"org": org, "editor": editor, "model": model, "is_custom_model": is_custom, "language": L}
                out += [
                    {"metric": "copilot_ide_code_suggestions",     "value": s,  "attrs": attrs},
                    {"metric": "copilot_ide_code_acceptances",     "value": a,  "attrs": attrs},
                    {"metric": "copilot_ide_code_lines_suggested", "value": ls, "attrs": attrs},
                    {"metric": "copilot_ide_code_lines_accepted",  "value": la, "attrs": attrs},
                ]
        eu = float(ed.get("total_engaged_users", 0))
        out += [{"metric": "copilot_ide_engaged_users", "value": eu, "attrs": {"org": org, "editor": editor}}]

    # ---- IDE Chat (new shape); legacy fallback if needed
    ide_chat = (last.get("copilot_ide_chat") or {})
    if ide_chat.get("editors"):
        for ed in (ide_chat.get("editors") or []):
            editor = _first(ed.get("name"), ed.get("editor"))
            for m in (ed.get("models") or []):
                model = _first(m.get("name"), m.get("model"))
                is_custom = str(bool(m.get("is_custom_model", False))).lower()
                attrs = {"org": org, "editor": editor, "model": model, "is_custom_model": is_custom}
                out += [
                    {"metric": "copilot_ide_chat_chats",         "value": float(m.get("total_chats", 0)),                 "attrs": attrs},
                    {"metric": "copilot_ide_chat_insertions",    "value": float(m.get("total_chat_insertion_events", 0)), "attrs": attrs},
                    {"metric": "copilot_ide_chat_copies",        "value": float(m.get("total_chat_copy_events", 0)),      "attrs": attrs},
                    {"metric": "copilot_ide_chat_engaged_users", "value": float(m.get("total_engaged_users", 0)),         "attrs": attrs},
                ]
    else:
        legacy = (last.get("copilot_chat") or {})
        for c in (legacy.get("clients") or []):
            client = _first(c.get("client"), c.get("name"))
            turns  = float(c.get("total_chat_turns", 0))
            acc    = float(c.get("total_chat_acceptances", 0))
            attrs  = {"org": org, "editor": client, "client": client, "model": "unknown", "is_custom_model": "false"}
            out += [
                {"metric": "copilot_ide_chat_chats",         "value": turns, "attrs": attrs},
                {"metric": "copilot_ide_chat_insertions",    "value": acc,   "attrs": attrs},
                {"metric": "copilot_ide_chat_copies",        "value": 0.0,   "attrs": attrs},
                {"metric": "copilot_ide_chat_engaged_users", "value": 0.0,   "attrs": attrs},
            ]

    # ---- GitHub.com chat
    dotcom_chat = (last.get("copilot_dotcom_chat") or {})
    for m in (dotcom_chat.get("models") or []):
        model = _first(m.get("name"), m.get("model"))
        is_custom = str(bool(m.get("is_custom_model", False))).lower()
        attrs = {"org": org, "model": model, "is_custom_model": is_custom}
        out += [
            {"metric": "copilot_dotcom_chat_chats",         "value": float(m.get("total_chats", 0)),          "attrs": attrs},
            {"metric": "copilot_dotcom_chat_engaged_users", "value": float(m.get("total_engaged_users", 0)), "attrs": attrs},
        ]

    # ---- GitHub.com PR summaries
    dotcom_pr = (last.get("copilot_dotcom_pull_requests") or {})
    for repo in (dotcom_pr.get("repositories") or []):
        for m in (repo.get("models") or []):
            model = _first(m.get("name"), m.get("model"))
            is_custom = str(bool(m.get("is_custom_model", False))).lower()
            attrs = {"org": org, "model": model, "is_custom_model": is_custom}
            out += [
                {"metric": "copilot_dotcom_pr_summaries_created", "value": float(m.get("total_pr_summaries_created", 0)), "attrs": attrs}
            ]

    return out

def poller():
    while True:
        try:
            until = datetime.now(timezone.utc).replace(microsecond=0)
            since = until - timedelta(days=DAYS_BACK)
            series = []
            per_org_points = Counter()

            for org in ORGS:
                tok = token_for_org(org)
                if not tok:
                    print(f"[WARN] Skipping '{org}': no token configured.")
                    continue
                try:
                    pts = pull_org(org, since, until, tok)
                    if pts:
                        series.extend(pts)
                        per_org_points[org] += len(pts)
                except requests.HTTPError as he:
                    status = getattr(he.response, "status_code", "NA")
                    print(f"[WARN] pull {org}: HTTP {status} - {he}")
                except Exception as e:
                    print(f"[WARN] pull {org}:", e)

            if series:
                LATEST["asof"] = datetime.now(timezone.utc).isoformat()
                LATEST["series"] = series
                ok_orgs = ", ".join(f"{o}:{c}" for o, c in per_org_points.items() if c)
                print(f"[OK] exported {len(series)} points from orgs [{ok_orgs}] at {LATEST['asof']}")
                # Force a flush so the collector sees metrics immediately
                try:
                    provider.force_flush()
                except Exception:
                    pass
            else:
                print("[WARN] no points exported in this cycle (all orgs failed or no data)")

        except Exception as e:
            print("[WARN] poll loop:", e)
        time.sleep(POLL_INTERVAL)

threading.Thread(target=poller, daemon=True).start()

# ---- Observables: register EXACT names we emit above
_METRICS = [
    "copilot_active_users",
    "copilot_engaged_users",
    "copilot_ide_acceptance_rate",
    "copilot_ide_code_suggestions",
    "copilot_ide_code_acceptances",
    "copilot_ide_code_lines_suggested",
    "copilot_ide_code_lines_accepted",
    "copilot_ide_engaged_users",
    "copilot_ide_chat_chats",
    "copilot_ide_chat_insertions",
    "copilot_ide_chat_copies",
    "copilot_ide_chat_engaged_users",
    "copilot_dotcom_chat_chats",
    "copilot_dotcom_chat_engaged_users",
    "copilot_dotcom_pr_summaries_created",
]
def obs(name):
    def cb(_):
        return [Observation(s["value"], attributes=s["attrs"])
                for s in LATEST["series"] if s["metric"] == name]
    return cb
for n in _METRICS:
    meter.create_observable_gauge(name=n, callbacks=[obs(n)])

print("copilot-bridge up; orgs:", ORGS)
print("Auth source per org:",
      {o: ("GITHUB_CREDS" if o in CREDS_MAP else
           ("ENVVAR" if os.getenv(_slug_env_key(o)) else
            ("MAP" if o in TOK_MAP else
             ("GLOBAL" if GLOBAL_TOKEN else "NONE"))))
       for o in ORGS})

while True:
    time.sleep(3600)

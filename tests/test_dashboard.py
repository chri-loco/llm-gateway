"""The provisioned Grafana dashboard parses and only queries metrics the gateway exports."""

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD = ROOT / "observability" / "grafana" / "dashboards" / "llm-gateway.json"
PROVISIONING = ROOT / "observability" / "grafana" / "llm-gateway-dashboards.yaml"

# Prometheus names of the instruments in app/infra/telemetry.py.
EXPORTED = {
    "llmgw_requests_total",
    "llmgw_tokens_total",
    "llmgw_cost_USD_total",
    "llmgw_provider_latency_milliseconds_bucket",
    "llmgw_cache_tokens_saved_total",
    "llmgw_cache_cost_saved_USD_total",
    "llmgw_cache_verifier_cost_USD_total",
    "llmgw_provider_attempts_total",
    "llmgw_fallbacks_total",
    "llmgw_breaker_state",
    "llmgw_access_denied_total",
    "llmgw_pii_entities_total",
    "llmgw_cascade_escalation_cost_USD_total",
}


def test_dashboard_is_valid_and_uses_only_exported_metrics():
    dash = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    panels = dash["panels"]
    exprs = [t["expr"] for p in panels for t in p.get("targets", [])]

    assert dash["uid"] == "llmgw-overview"
    assert len({p["id"] for p in panels}) == len(panels)
    assert all(p["gridPos"]["x"] + p["gridPos"]["w"] <= 24 for p in panels)
    used = {m for e in exprs for m in re.findall(r"\bllmgw_[A-Za-z_]+", e)}
    assert used <= EXPORTED, used - EXPORTED
    assert used == EXPORTED  # every exported metric is on the dashboard


def test_provisioning_points_at_the_mounted_folder():
    config = yaml.safe_load(PROVISIONING.read_text(encoding="utf-8"))
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    path = config["providers"][0]["options"]["path"]
    assert f"./observability/grafana/dashboards:{path}:ro" in compose


def test_queries_use_the_export_interval_as_min_step():
    # The lgtm datasource assumes a 60 s scrape, which makes $__rate_interval 4 minutes; the
    # gateway pushes metrics every 10 s, so every query declares it and reacts within ~40 s.
    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    targets = [t for p in dashboard["panels"] for t in p.get("targets", [])]

    assert targets
    assert {t.get("interval") for t in targets} == {"10s"}


def test_error_rate_is_zero_not_empty_without_errors():
    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    [panel] = [p for p in dashboard["panels"] if p.get("title") == "Error rate"]

    assert (
        panel["targets"][0]["expr"].startswith("(sum(rate(")
        and "or vector(0))" in (panel["targets"][0]["expr"])
    )

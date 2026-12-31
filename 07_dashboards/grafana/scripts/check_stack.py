"""Check that the monitoring stack works end to end, from the host (make grafana-check).

    1. Loki is ready (its image has no tool for a container healthcheck)
    2. Prometheus reaches every target in config/prometheus/prometheus.yml
    3. Grafana loaded the alert rules and can evaluate them (not whether one is firing)
    4. every panel query in config/grafana/dashboards/ returns data, asked through Grafana, so
       this also checks Grafana's login and its data sources. Those of the ClickHouse Cloud
       dashboards only with --warehouse: they wake the company's warehouse, which costs money

A query that returns nothing fails the check: the metric was renamed, or its service is stopped.
Except in a panel that sets noValue ("None"): there, nothing is a normal answer (no errors logged).
Run it a minute or more after starting the stack: rates need a few scrapes.
Login: GF_SECURITY_ADMIN_USER / GF_SECURITY_ADMIN_PASSWORD, from the environment or --env-file.
"""

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DASHBOARDS = Path(__file__).resolve().parent.parent / "config" / "grafana" / "dashboards"


def fetch(url: str, login: str | None = None, body: dict | None = None) -> str:
    """GET, or POST when there is a body"""
    request = urllib.request.Request(url, data=json.dumps(body).encode() if body else None)
    request.add_header("Content-Type", "application/json")
    if login:
        request.add_header("Authorization", "Basic " + base64.b64encode(login.encode()).decode())
    try:
        with urllib.request.urlopen(request, timeout=70) as response:
            return response.read().decode()
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"HTTP {error.code}: {error.read().decode()[:200].strip()}") from error
    except OSError as error:
        raise RuntimeError(f"no answer ({error})") from error


def setting(name: str, env_file: Path) -> str:
    if name in os.environ:
        return os.environ[name]
    for line in env_file.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == name:
            return value.strip().strip("'\"")
    sys.exit(f"{name} is not set in the environment or in {env_file}")


def check_loki(url: str) -> list[str]:
    # Loki only starts its 15 second warm-up when it is first asked, so ask for up to 30
    for attempt in range(7):
        try:
            fetch(f"{url}/ready")
            print("ok    loki is ready")
            return []
        except RuntimeError as error:
            problem = f"loki: {error}"
            if attempt < 6:
                time.sleep(5)
    return [problem]


def check_targets(url: str) -> list[str]:
    try:
        targets = json.loads(fetch(f"{url}/api/v1/targets?state=active"))["data"]["activeTargets"]
    except RuntimeError as error:
        return [f"prometheus: {error}"]
    problems = []
    for target in sorted(targets, key=lambda t: t["labels"]["job"]):
        job = target["labels"]["job"]
        if target["health"] == "up":
            print(f"ok    target {job}")
        else:
            problems.append(f"target {job} is {target['health']}: {target['lastError'] or 'not scraped yet'}")
    return problems


def check_alert_rules(url: str, login: str) -> list[str]:
    try:
        groups = json.loads(fetch(f"{url}/api/prometheus/grafana/api/v1/rules", login))["data"]["groups"]
    except RuntimeError as error:
        return [f"alert rules: {error}"]
    rules = [rule for group in groups for rule in group["rules"]]
    if not rules:
        return ["alert rules: none loaded"]
    problems = []
    for rule in rules:
        if rule["health"] == "error":
            problems.append(f"alert rule {rule['name']}: {rule.get('lastError', 'evaluation failed')}")
        else:
            print(f"ok    alert rule {rule['name']}: {rule['state']}")
    return problems


def check_dashboards(url: str, login: str, warehouse: bool) -> list[str]:
    problems = []
    for file in sorted(DASHBOARDS.glob("*/*.json")):
        if file.parent.name == "clickhouse-cloud" and not warehouse:
            print(f"skip  {file.name}: make grafana-check-warehouse")
            continue
        dashboard = json.loads(file.read_text(encoding="utf-8"))
        # Without a filter, as when the dashboard is first opened
        variables = {v["name"]: v.get("allValue", v["query"]) for v in dashboard["templating"]["list"]}
        # The dashboard's own period where 15 minutes can be empty
        period = dashboard["time"] if file.parent.name == "clickhouse-cloud" else {"from": "now-15m", "to": "now"}
        found = 0
        for panel in dashboard["panels"]:
            for target in panel.get("targets", []):  # the alert list has none
                language = "rawSql" if "rawSql" in target else "expr"
                expr = target[language]
                for name, value in variables.items():
                    expr = expr.replace(f"${name}", value)
                query = {**target, language: expr, "intervalMs": 15000, "maxDataPoints": 500}
                try:
                    reply = json.loads(
                        fetch(f"{url}/api/ds/query", login, {**period, "queries": [query]})
                    )
                except RuntimeError as error:
                    problems.append(f"{file.name}: {panel['title']}: {error}")
                    continue
                frames = reply["results"][target["refId"]].get("frames", [])
                if any(column for frame in frames for column in frame["data"]["values"]):
                    found += 1
                elif "noValue" not in panel["fieldConfig"]["defaults"]:
                    problems.append(f"{file.name}: {panel['title']}: no data for {expr}")
        print(f"ok    {file.name}: {found} queries return data")
    return problems


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--grafana", required=True)
    parser.add_argument("--prometheus", required=True)
    parser.add_argument("--loki", required=True)
    parser.add_argument("--env-file", required=True, type=Path)
    parser.add_argument("--warehouse", action="store_true", help="also query the company's ClickHouse Cloud")
    args = parser.parse_args()
    login = ":".join(setting(f"GF_SECURITY_ADMIN_{part}", args.env_file) for part in ("USER", "PASSWORD"))

    problems = (
        check_loki(args.loki)
        + check_targets(args.prometheus)
        + check_alert_rules(args.grafana, login)
        + check_dashboards(args.grafana, login, args.warehouse)
    )
    for problem in problems:
        print(f"FAIL  {problem}")
    if problems:
        sys.exit(1)


if __name__ == "__main__":
    main()

"""`operationsdo client <client> …`: what it requests from operations.do and what it prints."""

import json

from click.testing import CliRunner

from operations.cli import cli
from operations.commands import client_sync

SUITE = {"id": "s1", "slug": "mysuite", "parent_id": None}
SHOP = {"id": "c1", "slug": "shop", "parent_id": "s1"}
BLOG = {"id": "c2", "slug": "blog", "parent_id": "s1"}
OTHER = {"id": "o1", "slug": "other", "parent_id": None}


def view(cid, slug, parent, apps=(), droplets=(), dbs=(), total=0.0, how="registered"):
    t = {"apps": sum(a["monthly_usd"] for a in apps), "droplets": sum(d["monthly_usd"] for d in droplets),
         "databases": sum(d["monthly_usd"] for d in dbs)}
    t["total"] = round(sum(t.values()), 2)
    return {"id": cid, "slug": slug, "parent_id": parent, "app_platform": how, "apps": list(apps),
            "droplets": list(droplets), "databases": list(dbs), "totals": t, "rollup": {**t, "total": total or t["total"]}}


APP = {"id": "a-1", "name": "shop-prod", "monthly_usd": 15.0, "components": [
    {"name": "web", "kind": "service", "instance_size": "apps-s-1vcpu-1gb", "instance_count": 1,
     "monthly_usd": 10.0, "source": "list_price", "run_command": None},
    {"name": "worker", "kind": "worker", "instance_size": "apps-s-1vcpu-0.5gb", "instance_count": 1,
     "monthly_usd": 5.0, "source": "invoice", "run_command": "python worker.py"}]}
COSTS = {
    "client": view("s1", "mysuite", None, total=29.5), "monthly_usd": 29.5, "currency": "USD",
    "clients": [
        view("s1", "mysuite", None, total=29.5, how=""),
        view("c1", "shop", "s1", apps=[APP], dbs=[{"database": "shopdb", "cluster": "shared-pg", "monthly_usd": 2.5,
                                                    "source": "invoice", "note": "shared by 2 sub-apps"}]),
        view("c2", "blog", "s1", droplets=[{"name": "blog-prod", "size": "s-1vcpu-2gb", "monthly_usd": 12.0,
                                            "source": "list_price", "ip": "203.0.113.10"}]),
    ],
    "unassigned": {"monthly_usd": 6.0, "apps": [], "clusters": [],
                   "droplets": [{"name": "stray", "size": "s-1vcpu-1gb", "monthly_usd": 6.0, "ip": "203.0.113.9"}]},
}


def run(monkeypatch, *args, costs=COSTS):
    calls = []

    def fake(method, url, headers, payload=None):
        calls.append((method, url.split("/api/v1", 1)[1], payload))
        path = url.split("/api/v1", 1)[1]
        if path == "/user/clients":
            return [SUITE, SHOP, BLOG, OTHER]
        if path.endswith("/costs"):
            return costs
        return {"id": "new"}

    monkeypatch.setattr(client_sync, "_request", fake)
    result = CliRunner().invoke(cli, ["client", *args, "--token", "ops_x", "--api-url", "https://ops.example.com"])
    return result, calls


def test_existing_commands_still_resolve(monkeypatch):
    result, calls = run(monkeypatch, "list")
    assert result.exit_code == 0, result.output
    assert calls == [("GET", "/user/clients", None)]


def test_summary_per_subapp_and_total(monkeypatch):
    result, calls = run(monkeypatch, "mysuite")
    assert result.exit_code == 0, result.output
    assert ("GET", "/user/clients/s1/costs", None) in calls
    assert "shop" in result.output and "shop-prod" in result.output and "29.50" in result.output
    assert "blog" in result.output and "12.00" in result.output


def test_subapp_detail_lists_components_with_cost_and_source(monkeypatch):
    result, _ = run(monkeypatch, "mysuite", "subapps", "shop")
    assert result.exit_code == 0, result.output
    assert "worker" in result.output and "invoice" in result.output and "list_price" in result.output
    assert "shopdb @ shared-pg" in result.output and "shared by 2 sub-apps" in result.output


def test_components_of_one_app(monkeypatch):
    result, _ = run(monkeypatch, "mysuite", "subapps", "shop", "apps", "shop-prod", "components")
    assert result.exit_code == 0, result.output
    assert "python worker.py" in result.output and "apps-s-1vcpu-1gb×1" in result.output


def test_subapp_must_belong_to_the_client(monkeypatch):
    result, _ = run(monkeypatch, "mysuite", "subapps", "other")
    assert result.exit_code != 0 and "not a sub-app" in result.output


def test_assign_records_a_manual_row_only(monkeypatch):
    result, calls = run(monkeypatch, "mysuite", "subapps", "shop", "assign", "database", "olddb", "--cluster", "shared-pg")
    assert result.exit_code == 0, result.output
    assert calls[-1] == ("POST", "/user/clients/c1/resources/databases",
                         {"database_name": "olddb", "cluster_name": "shared-pg", "engine": "pg"})
    result, calls = run(monkeypatch, "mysuite", "subapps", "shop", "assign", "app", "shop-prod")
    assert calls[-1] == ("POST", "/user/clients/c1/resources/services", {"name": "shop-prod", "kind": "app_platform"})


def test_unassigned_needs_an_account_wide_view(monkeypatch):
    result, _ = run(monkeypatch, "mysuite", "unassigned")
    assert result.exit_code == 0 and "stray" in result.output
    result, _ = run(monkeypatch, "mysuite", "unassigned", costs={**COSTS, "unassigned": None})
    assert result.exit_code != 0 and "account-wide" in result.output


def test_refresh_then_costs(monkeypatch):
    result, calls = run(monkeypatch, "mysuite", "costs", "--refresh")
    assert result.exit_code == 0, result.output
    methods = [(m, p) for m, p, _ in calls]
    assert methods.index(("POST", "/user/clients/s1/cloud-refresh")) < methods.index(("GET", "/user/clients/s1/costs"))


def test_json(monkeypatch):
    result, _ = run(monkeypatch, "mysuite", "subapps", "blog", "--json")
    assert json.loads(result.output.split("\n", 1)[1] if result.output.startswith("target") else result.output)["slug"] == "blog"

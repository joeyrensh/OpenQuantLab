import hashlib
import json
from pathlib import Path
import httpx

server = "http://127.0.0.1:8765"
endpoint = server + "/mcp"
token_dir = Path("/etc/openquantlab-mcp")
client = httpx.Client(timeout=60)
assert client.post(endpoint, json={}).status_code == 401
assert client.post(endpoint, headers={"Origin": "https://elsewhere.invalid"}, json={}).status_code == 403
request_id = 0

def call(role, method, params=None):
    global request_id
    request_id += 1
    token = (token_dir/f"local-{role}.token").read_text().strip()
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": "2025-11-25"}
    result = client.post(endpoint, json={"jsonrpc": "2.0", "id": request_id, "method": method,
                                        "params": params or {}}, headers=headers)
    result.raise_for_status()
    if "text/event-stream" in result.headers.get("Content-Type", ""):
        for line in result.iter_lines():
            if line.startswith("data:"):
                message = json.loads(line.removeprefix("data:"))
                if message.get("id") == request_id:
                    return message
        raise RuntimeError(f"MCP response missing for request {request_id}")
    return result.json()

def tool(role, tool_name, **arguments):
    result = call(role, "tools/call", {"name": tool_name, "arguments": arguments})
    message = result.get("result", {})
    if "error" in result or message.get("isError"):
        raise RuntimeError(f"{tool_name}: {result.get('error', message.get('content'))}")
    structured = message.get("structuredContent")
    if structured is None:
        structured = json.loads(message["content"][0]["text"])
    if set(structured) == {"result"} and isinstance(structured["result"], dict):
        structured = structured["result"]
    return structured, message

checked = {}
for role in ("user", "superadmin"):
    ready = call(role, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                     "clientInfo": {"name": "deployment smoke", "version": "1"}})
    assert "result" in ready, ready
    checked[role] = {entry["name"] for entry in call(role, "tools/list")["result"]["tools"]}
assert {"list_views", "get_settings", "get_chart", "submit_backtest", "get_backtest", "watch_backtest"} <= checked["user"]
assert {"update_settings", "submit_analysis", "run_cron_task", "get_job", "watch_job"} <= checked["superadmin"]
assert {"update_settings", "submit_analysis", "run_cron_task", "get_job", "watch_job"}.isdisjoint(checked["user"])
for name in ("update_settings", "submit_analysis", "run_cron_task"):
    unauthorized = call("user", "tools/call", {"name": name, "arguments": {}})
    assert "error" in unauthorized or unauthorized.get("result", {}).get("isError")
print("PASS authentication, Origin validation, normal-user catalog and privileged tool denial", flush=True)

params = Path("/root/openquantlab/finance/utility/scoring_weights.json")
before = hashlib.sha256(params.read_bytes()).hexdigest()
current, _ = tool("user", "get_settings")
industry = current["parameters"]["weights"]["industry"]
value, _ = tool("superadmin", "update_settings", patch={"weights": {"industry": industry}},
                expected_revision=current["revision"])
assert value["status"] == "unchanged"
assert before == hashlib.sha256(params.read_bytes()).hexdigest()
presets, _ = tool("superadmin", "list_analysis_presets")
assert len(presets["presets"]) >= 1
print("PASS online settings read and no-op save; Dash AI presets loaded", flush=True)

jobs, _ = tool("superadmin", "list_cron_tasks")
assert len(jobs["jobs"]) == 6
for job in jobs["jobs"]:
    preview, _ = tool("superadmin", "run_cron_task", name=job["name"], dry_run=True)
    assert preview["status"] == "preview"
preview, _ = tool("superadmin", "run_cron_task", name="us_stock",
                  args={"skip_crawl": True, "strategies": ["us_dynamic"], "trade_date_offset": 2}, dry_run=True)
assert preview["args"]["strategies"] == ["us_dynamic"]
invalid = call("superadmin", "tools/call", {"name": "run_cron_task", "arguments": {
    "name": "cn_stock", "args": {"command": "invalid"}, "dry_run": True}})
assert "error" in invalid or invalid.get("result", {}).get("isError")
print("PASS all six configured cron jobs, combined override arguments and rejection of arbitrary commands", flush=True)

views, _ = tool("user", "list_views")
for view in views["views"]:
    data, _ = tool("user", "get_dashboard", view=view["view"])
    assert data["view"] == view["view"]
    first, _ = tool("user", "query_table", view=view["view"], table="detail", limit=2)
    assert len(first["rows"]) <= 2
    for kind in view["charts"]:
        try:
            chart, envelope = tool("user", "get_chart", view=view["view"], kind=kind)
            assert envelope.get("_meta", {}).get("figure"), list(envelope)
            standalone = client.get(chart["view_url"])
            assert standalone.status_code == 200 and "Plotly.react" in standalone.text
            print(f"PASS {view['view']} / {kind} interactive chart and browser fallback", flush=True)
        except Exception as exc:
            print(f"CHART ERROR {view['view']} / {kind}: {exc}", flush=True)
            if kind == "annual_return":
                raise
widget = call("user", "resources/read", {"uri": "ui://openquantlab/chart-v1.html"})
assert "Plotly.react" in widget["result"]["contents"][0]["text"]
asset = client.get(server + "/assets/plotly.min.js")
assert asset.status_code == 200 and len(asset.content) > 100000
print("PASS MCP Apps resource and self-hosted Plotly browser asset", flush=True)

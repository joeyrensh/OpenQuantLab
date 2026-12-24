"""Live two-account smoke for the running MCP service: quota is per account, not per token.

Run it on the server after `sh install.sh`, or after any change to jobs.py, server.py or
the account claim in gateway.py:

    /root/openquantlab/finance/mcp_service/.venv/bin/python smoke_accounts.py [mode]

mode `isolated` (default) submits one analysis and proves another account cannot read it.
mode `quota` fills one account's ceiling and proves a second account is still accepted.
Both modes talk to the private loopback only, and both spend real model calls; the jobs
they create are cleaned up with the normal one-day job state expiry.
"""
import asyncio
import json
from pathlib import Path
import sys

import httpx

ENDPOINT = "http://127.0.0.1:8765/mcp"
TOKEN_FILE = Path("/etc/openquantlab-mcp/local-superadmin.token")
FIRST, SECOND = "smoke-account-a", "smoke-account-b"
failures = []


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label + (f"  [{detail}]" if detail else ""), flush=True)
    if not ok:
        failures.append(label)


class Session:
    """One MCP session that claims to act for one signed-in Dash account."""

    def __init__(self, client, account):
        self.client, self.account = client, account
        self.next_id = 0

    async def call(self, method, params=None):
        self.next_id += 1
        response = await self.client.post(ENDPOINT, headers={
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-11-25",
            "X-OpenQuant-Account": self.account,
        }, json={"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})
        response.raise_for_status()
        if "text/event-stream" not in response.headers.get("Content-Type", ""):
            return response.json()
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                message = json.loads(line.removeprefix("data:"))
                if message.get("id") == self.next_id:
                    return message
        raise RuntimeError(f"no MCP response for {method}")

    async def tool(self, name, **arguments):
        message = await self.call("tools/call", {"name": name, "arguments": arguments})
        if "error" in message:
            return {"_error": str(message["error"].get("message", message["error"]))}
        result = message.get("result", {})
        text = next((item.get("text", "") for item in result.get("content", []) if item.get("type") == "text"), "")
        if result.get("isError"):
            return {"_error": text}
        structured = result.get("structuredContent")
        if structured is None:
            try:
                structured = json.loads(text)
            except json.JSONDecodeError:
                structured = {"text": text}
        return structured.get("result", structured) if set(structured) == {"result"} else structured


async def main(mode):
    token = TOKEN_FILE.read_text().strip()
    async with httpx.AsyncClient(timeout=120) as client:
        sessions = {}
        for account in ((FIRST, SECOND) if mode == "quota" else (FIRST, SECOND)):
            session = Session(client, account)
            session.token = token
            await session.call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                              "clientInfo": {"name": "account smoke", "version": "1"}})
            sessions[account] = session

        refusal = await sessions[FIRST].tool("submit_custom_research", prompt="", view="cn_dynamic")
        check("a refusal reaches the caller with its own reason",
              "prompt between 1 and 8,000 characters" in refusal.get("_error", ""),
              str(refusal.get("_error"))[:120])

        if mode == "quota":
            jobs = [await sessions[FIRST].tool("submit_stock_analysis", symbol="SH601808", view="cn_dynamic")
                    for _ in range(2)]
            check("one account may run its configured share", all("job_id" in job for job in jobs), str(jobs)[:120])
            over = await sessions[FIRST].tool("submit_stock_analysis", symbol="SH600845", view="cn_dynamic")
            check("its third submission is refused by the account ceiling",
                  "This account already has" in over.get("_error", ""), str(over.get("_error"))[:150])
        else:
            jobs = [await sessions[FIRST].tool("submit_stock_analysis", symbol="SH601808", view="cn_dynamic")]
            check("an analysis job was created", "job_id" in jobs[0], str(jobs[0])[:120])
        other = await sessions[SECOND].tool("submit_stock_analysis", symbol="SZ000625", view="cn_dynamic")
        check("a different account on the same token is still accepted", "job_id" in other, str(other)[:120])

        hidden = await sessions[SECOND].tool("get_job", job_id=jobs[0]["job_id"])
        check("account B cannot read account A's task", hidden.get("status") == "not_found", str(hidden)[:120])
        own = await sessions[FIRST].tool("get_job", job_id=jobs[0]["job_id"])
        check("account A reads its own task", own.get("status") in ("queued", "running", "done", "failed"),
              str(own.get("status")))

    print("ACCOUNT SMOKE FAILURES: " + ",".join(failures) if failures else "ACCOUNT SMOKE CLEAN", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "isolated")))

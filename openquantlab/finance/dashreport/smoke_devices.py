"""Live two-device smoke for the Strategy Assistant: state follows the signed-in account.

A "device" here is one cookie jar. The checks cost nothing in `read` mode; the other two
modes walk the preview-card lifecycle and are meant to be run around a Dash restart.

    python finance/dashreport/smoke_devices.py read
    python finance/dashreport/smoke_devices.py preview      # leaves a card pending
    # systemctl restart ... or however Dash is managed on this server
    python finance/dashreport/smoke_devices.py restore      # new process, new device

Credentials come from the environment and are never stored here:
    DASH_URL (default http://127.0.0.1), SMOKE_USER, SMOKE_PASSWORD
`preview` spends one planning round with the model; `restore` spends none, and it cancels
the card so nothing is ever submitted.
"""
from http.cookiejar import CookieJar
import json
import os
import sys
import uuid

import httpx

BASE = os.environ.get("DASH_URL", "http://127.0.0.1").rstrip("/")
PREFIX = "/dash-financial-report/chat"
LOGIN = "/dash-financial-report/_session"
STATE = "/tmp/cline/card_state.json"
failures = []


def device():
    return httpx.Client(cookies=httpx.Cookies(CookieJar()), timeout=300,
                        headers={"Origin": BASE})


def sign_in():
    browser = device()
    username, password = os.environ.get("SMOKE_USER"), os.environ.get("SMOKE_PASSWORD")
    if not username or not password:
        raise SystemExit("Set SMOKE_USER and SMOKE_PASSWORD before running this smoke.")
    response = browser.post(f"{BASE}{LOGIN}", json={"username": username, "password": password})
    assert response.status_code == 200, f"sign-in failed: {response.status_code} {response.text[:200]}"
    return browser


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label + (f"  [{detail}]" if detail else ""), flush=True)
    if not ok:
        failures.append(label)


def state():
    with open(STATE, encoding="utf-8") as handle:
        return json.load(handle)


mode = sys.argv[1] if len(sys.argv) > 1 else "read"
first, second = sign_in(), sign_in()
first_tab, second_tab = uuid.uuid4().hex, uuid.uuid4().hex

first_identity = first.get(f"{BASE}{PREFIX}/session").json()
second_identity = second.get(f"{BASE}{PREFIX}/session").json()
check("two devices of one account resolve to one owner",
      first_identity.get("identity") == second_identity.get("identity") and bool(first_identity.get("identity")),
      f"identity={first_identity.get('identity')} role={first_identity.get('role')}")
check("they really hold different session cookies", dict(first.cookies) != dict(second.cookies))

if mode == "read":
    body = second.get(f"{BASE}{PREFIX}/conversation", params={"conversation_id": second_tab}).json()
    check("the restore endpoint answers with the account's kept rounds", isinstance(body.get("turns"), list),
          str(body)[:120])
    check("tasks are listed for the account on any device",
          first.get(f"{BASE}{PREFIX}/jobs").json().get("jobs", []) == second.get(f"{BASE}{PREFIX}/jobs").json().get("jobs", []),
          str(second.get(f"{BASE}{PREFIX}/jobs").json())[:120])
elif mode == "preview":
    reply = first.post(f"{BASE}{PREFIX}/messages", json={
        "text": "回测中海油服，只给我确认卡，先不要提交执行", "conversation_id": first_tab,
        "tab_scoped": True, "history": [], "theme": "light",
    })
    body = reply.json() if reply.status_code == 200 else {}
    card = body.get("confirmation") or {}
    check("the account received a confirmation card", bool(card.get("id")), str(card)[:160])
    restored = first.get(f"{BASE}{PREFIX}/conversation", params={"conversation_id": first_tab}).json()
    check("the card can be restored in the same tab", restored.get("confirmation", {}).get("id") == card.get("id"))
    check("the rounds of this conversation come back as well", bool(restored.get("turns")),
          str(restored.get("turns"))[:160])
    os.makedirs(os.path.dirname(STATE), exist_ok=True, mode=0o700)
    with open(STATE, "w", encoding="utf-8") as handle:
        json.dump({"card_id": card.get("id")}, handle)
elif mode == "restore":
    saved = state()
    # A new device, and after a Dash restart a new process: only the account state can
    # still know this card.
    restored = second.get(f"{BASE}{PREFIX}/conversation", params={"conversation_id": second_tab}).json()
    check("the card survived the restart", restored.get("confirmation", {}).get("id") == saved["card_id"],
          f"restored={restored.get('confirmation', {}).get('id')}")
    check("the earlier rounds came back to a fresh device", bool(restored.get("turns")),
          str(restored.get("turns"))[:160])
    cancelled = second.post(f"{BASE}{PREFIX}/cancel", json={"id": saved["card_id"], "conversation_id": second_tab})
    check("the fresh device can cancel it", cancelled.status_code == 200, f"{cancelled.status_code} {cancelled.text[:80]}")
    after = second.get(f"{BASE}{PREFIX}/conversation", params={"conversation_id": second_tab}).json()
    check("cancelling cleared the stored copy too", not after.get("confirmation"), str(after)[:120])
    check("nothing was submitted", second.get(f"{BASE}{PREFIX}/jobs").json().get("jobs", []) == [],
          str(second.get(f"{BASE}{PREFIX}/jobs").json())[:160])
else:
    raise SystemExit("mode must be read, preview or restore")

print("DEVICE SMOKE FAILURES: " + ",".join(failures) if failures else "DEVICE SMOKE CLEAN", flush=True)
sys.exit(1 if failures else 0)

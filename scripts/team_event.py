"""Send one signed team-bot event to a brain, like preppr does. Stdlib only.

    TEAM_BRAIN_URL=https://<host>/v1/team/events TEAM_BRAIN_SECRET=... \
      python scripts/team_event.py --business biz_test ask "what did we agree about suppliers?"

Kinds: message <text> | remember <text> | decision <text> | ask <text> | summary [period]
       | created <business name> | joined <name> | left <name>
Use --role guest|staff|owner, --phone, --name, --id (repeat an id to test retries).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime

COMMANDS = {"remember", "decision", "ask", "summary"}
KINDS = {"message": "message", "created": "business_created", "joined": "member_joined",
         "left": "member_left"}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("what", choices=sorted(COMMANDS | set(KINDS)))
    p.add_argument("text", nargs="*")
    p.add_argument("--business", default="biz_test")
    p.add_argument("--role", default="staff", choices=["owner", "staff", "guest"])
    p.add_argument("--phone", default="+12015550155")
    p.add_argument("--name", default="Ravi")
    p.add_argument("--chat", default="group", choices=["group", "direct"])
    p.add_argument("--id", help="event id (default: random)")
    a = p.parse_args()

    url, secret = os.environ.get("TEAM_BRAIN_URL"), os.environ.get("TEAM_BRAIN_SECRET")
    if not url or not secret:
        sys.exit("Set TEAM_BRAIN_URL and TEAM_BRAIN_SECRET")

    mid = f"wamid.{uuid.uuid4().hex}"
    is_cmd = a.what in COMMANDS
    event = {
        "id": a.id or f"team_{mid}",
        "business": a.business,
        "kind": "command" if is_cmd else KINDS[a.what],
        "command": a.what if is_cmd else None,
        "chat": {"type": a.chat, "id": a.phone if a.chat == "direct" else "120363000000@g.us"},
        "sender": {"phone": a.phone, "userId": None, "name": a.name, "role": a.role},
        "message": {"id": mid, "type": "text", "text": " ".join(a.text)},
        "at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }
    body = json.dumps(event).encode()
    ts = str(int(time.time()))
    sig = "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + body,
                               hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "X-Preppr-Timestamp": ts,
        "X-Preppr-Signature": sig})
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=70) as r:
            status, out = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        status, out = e.code, e.read().decode()
    print(f"{status} in {time.time() - started:.1f}s  id={event['id']}")
    if out:
        try:
            for reply in json.loads(out).get("replies", []):
                print("> " + reply["text"].replace("\n", "\n> "))
        except (ValueError, AttributeError):
            print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

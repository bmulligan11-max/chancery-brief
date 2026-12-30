#!/usr/bin/env python3
"""Send docs/newsletter.md to Buttondown subscribers (optional step).

Behaviour:
- No BUTTONDOWN_API_KEY in the environment: prints a message and exits 0,
  so the workflow never fails just because email is not configured yet.
- With a key: creates an email via the Buttondown API v1
  (POST https://api.buttondown.com/v1/emails, Authorization: Token <key>).
  It is created as a DRAFT by default. Set BUTTONDOWN_SEND=1 to queue it
  for sending (status "about_to_send") instead. Recommended: run once in
  draft mode, check the draft in Buttondown, then flip to send mode.

The API key must come from the environment / GitHub Actions secrets only.
Never commit it to this repository.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

API_URL = "https://api.buttondown.com/v1/emails"
NEWSLETTER = Path(__file__).parent / "docs" / "newsletter.md"


def main() -> int:
    api_key = os.environ.get("BUTTONDOWN_API_KEY", "").strip()
    if not api_key:
        print("BUTTONDOWN_API_KEY not set; skipping email send.")
        return 0
    if not NEWSLETTER.exists():
        print(f"{NEWSLETTER} not found; nothing to send.")
        return 0

    text = NEWSLETTER.read_text(encoding="utf-8").strip()
    lines = text.splitlines()
    subject = "Chancery Brief"
    if lines and lines[0].startswith("# "):
        subject = lines[0][2:].strip()
        text = "\n".join(lines[1:]).strip()

    send = os.environ.get("BUTTONDOWN_SEND", "").strip() == "1"
    payload = {
        "subject": subject,
        "body": text,
        # "draft" = saved in Buttondown, not sent.
        # "about_to_send" = queued and sent to subscribers.
        "status": "about_to_send" if send else "draft",
    }
    request = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Token {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        print(f"Buttondown API error {exc.code}: {detail}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"Buttondown request failed: {exc.reason}", file=sys.stderr)
        return 1

    print(f"Buttondown email created: id={result.get('id')} "
          f"status={result.get('status', payload['status'])} "
          f"subject={subject!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

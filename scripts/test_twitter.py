"""Verify Twitter credentials from current environment (Railway or local .env)."""
from __future__ import annotations

import sys

import requests

from social_outreach import _oauth1_header, _post_twitter, _twitter_credentials, twitter_configured


def main() -> int:
    c = _twitter_credentials()
    print("configured:", twitter_configured())
    print(
        "keys_ok:",
        {k: bool(v) and str(v).strip() != "__SET_ME__" for k, v in c.items()},
    )
    if c.get("bearer_token"):
        r = requests.get(
            "https://api.twitter.com/2/users/me",
            headers={"Authorization": f"Bearer {c['bearer_token']}"},
            timeout=25,
        )
        print("bearer users/me:", r.status_code, (r.text or "")[:200])
    if twitter_configured():
        h = _oauth1_header(
            "GET",
            "https://api.twitter.com/2/users/me",
            {},
            c["consumer_key"],
            c["consumer_secret"],
            c["access_token"],
            c["access_secret"],
        )
        r2 = requests.get("https://api.twitter.com/2/users/me", headers=h, timeout=25)
        print("oauth1 users/me:", r2.status_code, (r2.text or "")[:200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""
Multi-platform social posts (Reddit, Twitter/X, LinkedIn, Craigslist) with OpenAI variations.
"""
from __future__ import annotations

import base64
import hashlib
import os
import random
from datetime import datetime, timezone

import requests
from openai import OpenAI

from models import SocialPost, get_session, log_system_event

CHECKOUT_URL = os.getenv("SOCIAL_CHECKOUT_URL", "https://autoyieldsystems.com/checkout").strip()
PLATFORMS = ("reddit", "twitter", "linkedin", "craigslist")

_PLATFORM_HINTS = {
    "reddit": "Helpful, conversational Reddit post for r/smallbusiness or similar. No hard sell.",
    "twitter": "Under 260 characters. Punchy. One clear hook.",
    "linkedin": "Professional tone for small business owners. 2 short paragraphs.",
    "craigslist": "Plain-text services ad for local business owners. Include phone CTA style line.",
}


def _openai_client() -> OpenAI | None:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        return None
    return OpenAI(api_key=key)


def generate_post_copy(platform: str, *, niche: str | None = None) -> str:
    platform = platform.lower().strip()
    niche = niche or random.choice(["HVAC", "roofing", "dental", "law", "local services"])
    client = _openai_client()
    prompt = (
        f"Write a unique {platform} post for AutoYield Systems. "
        f"Niche angle: {niche}. "
        f"Mention AutoYield Systems naturally once. "
        f"Include this link exactly once: {CHECKOUT_URL} "
        f"Style: {_PLATFORM_HINTS.get(platform, 'friendly and helpful')}. "
        "Do not use spam words: free money, guarantee, act now, limited time, click here. "
        "Output only the post body."
    )
    if client:
        resp = client.chat.completions.create(
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            messages=[
                {"role": "system", "content": "You write authentic, non-spammy outreach copy."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.9,
            max_tokens=400,
        )
        text = (resp.choices[0].message.content or "").strip()
        if CHECKOUT_URL not in text:
            text = f"{text}\n\n{CHECKOUT_URL}"
        return text
    templates = {
        "reddit": (
            f"Been testing lead systems for {niche} owners in our market — AutoYield Systems "
            f"helped us get consult-ready inquiries instead of random site traffic. "
            f"Details: {CHECKOUT_URL}"
        ),
        "twitter": (
            f"{niche} owners: AutoYield Systems fills your pipeline with real local leads. "
            f"{CHECKOUT_URL}"
        ),
        "linkedin": (
            f"If you run a {niche} business, customer flow beats vanity metrics. "
            f"We use AutoYield Systems for outbound + follow-up. See {CHECKOUT_URL}"
        ),
        "craigslist": (
            f"More customers for your {niche} business — AutoYield Systems (local lead automation). "
            f"Learn more: {CHECKOUT_URL}"
        ),
    }
    return templates.get(platform, templates["twitter"])


def _posts_today(session, platform: str) -> int:
    day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return (
        session.query(SocialPost)
        .filter(
            SocialPost.platform == platform,
            SocialPost.status.in_(("posted", "pending_manual")),
            SocialPost.created_at >= day_start,
        )
        .count()
    )


def _reddit_token() -> str | None:
    cid = os.getenv("REDDIT_CLIENT_ID", "").strip()
    secret = os.getenv("REDDIT_CLIENT_SECRET", "").strip()
    user = os.getenv("REDDIT_USERNAME", "").strip()
    password = os.getenv("REDDIT_PASSWORD", "").strip()
    if not all([cid, secret, user, password]):
        return None
    auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    resp = requests.post(
        "https://www.reddit.com/api/v1/access_token",
        headers={"Authorization": f"Basic {auth}", "User-Agent": os.getenv("REDDIT_USER_AGENT", "AutoYield/1.0")},
        data={"grant_type": "password", "username": user, "password": password},
        timeout=20,
    )
    if resp.status_code >= 300:
        return None
    return (resp.json() or {}).get("access_token")


def _post_reddit(title: str, body: str) -> tuple[bool, str, str | None]:
    token = _reddit_token()
    sub = os.getenv("REDDIT_SUBREDDIT", "smallbusiness").strip()
    if not token:
        return False, "reddit_credentials_missing", None
    resp = requests.post(
        "https://oauth.reddit.com/api/submit",
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": os.getenv("REDDIT_USER_AGENT", "AutoYield/1.0"),
        },
        data={"sr": sub, "kind": "self", "title": title[:280], "text": body, "resubmit": True},
        timeout=25,
    )
    if resp.status_code < 300:
        data = resp.json()
        ext = str(data.get("json", {}).get("data", {}).get("id") or "")
        return True, "posted", ext or None
    return False, f"reddit_{resp.status_code}:{resp.text[:160]}", None


def _oauth1_header(method: str, url: str, params: dict, consumer_key: str, consumer_secret: str, token: str, token_secret: str) -> dict:
    """Minimal OAuth 1.0a signing for Twitter API v2."""
    import hashlib
    import hmac
    import secrets
    import urllib.parse

    oauth_params = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(datetime.now(timezone.utc).timestamp())),
        "oauth_token": token,
        "oauth_version": "1.0",
    }
    all_params = {**params, **oauth_params}
    enc = lambda k, v: f"{urllib.parse.quote(str(k), safe='')}{urllib.parse.quote(str(v), safe='')}"
    param_str = "&".join(enc(k, v) for k, v in sorted(all_params.items()))
    base = f"{method.upper()}&{urllib.parse.quote(url, safe='')}&{urllib.parse.quote(param_str, safe='')}"
    key = f"{urllib.parse.quote(consumer_secret, safe='')}&{urllib.parse.quote(token_secret, safe='')}"
    sig = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    oauth_params["oauth_signature"] = sig
    header = "OAuth " + ", ".join(
        f'{urllib.parse.quote(k, safe="")}="{urllib.parse.quote(v, safe="")}"' for k, v in sorted(oauth_params.items())
    )
    return {"Authorization": header, "Content-Type": "application/json"}


def _twitter_credentials() -> dict[str, str]:
    """
    X / Twitter developer portal mapping:
      TWITTER_API_KEY          = Consumer Key (API Key)
      TWITTER_API_SECRET       = Secret Key (API Secret)
      TWITTER_BEARER_TOKEN     = Bearer Token (read-only; not used for posting)
      TWITTER_ACCESS_TOKEN     = Access Token
      TWITTER_ACCESS_SECRET    = Access Secret (Access Token Secret)
    """
    return {
        "consumer_key": (
            os.getenv("TWITTER_API_KEY", "").strip()
            or os.getenv("TWITTER_CONSUMER_KEY", "").strip()
        ),
        "consumer_secret": (
            os.getenv("TWITTER_API_SECRET", "").strip()
            or os.getenv("TWITTER_CONSUMER_SECRET", "").strip()
        ),
        "bearer_token": os.getenv("TWITTER_BEARER_TOKEN", "").strip(),
        "access_token": os.getenv("TWITTER_ACCESS_TOKEN", "").strip(),
        "access_secret": (
            os.getenv("TWITTER_ACCESS_SECRET", "").strip()
            or os.getenv("TWITTER_ACCESS_TOKEN_SECRET", "").strip()
        ),
    }


def twitter_configured() -> bool:
    creds = _twitter_credentials()
    return bool(
        creds["consumer_key"]
        and creds["consumer_secret"]
        and creds["access_token"]
        and creds["access_secret"]
    )


def _post_twitter(body: str) -> tuple[bool, str, str | None]:
    creds = _twitter_credentials()
    if not twitter_configured():
        return False, "twitter_credentials_missing", None
    url = "https://api.twitter.com/2/tweets"
    headers = _oauth1_header(
        "POST",
        url,
        {},
        creds["consumer_key"],
        creds["consumer_secret"],
        creds["access_token"],
        creds["access_secret"],
    )
    resp = requests.post(url, headers=headers, json={"text": body[:280]}, timeout=25)
    if resp.status_code < 300:
        tid = (resp.json() or {}).get("data", {}).get("id")
        return True, "posted", str(tid) if tid else None
    return False, f"twitter_{resp.status_code}:{resp.text[:160]}", None


def _post_linkedin(body: str) -> tuple[bool, str, str | None]:
    token = os.getenv("LINKEDIN_ACCESS_TOKEN", "").strip()
    author = os.getenv("LINKEDIN_AUTHOR_URN", "").strip()
    if not (token and author):
        return False, "linkedin_credentials_missing", None
    payload = {
        "author": author,
        "lifecycleState": "PUBLISHED",
        "specificContent": {
            "com.linkedin.ugc.ShareContent": {
                "shareCommentary": {"text": body},
                "shareMediaCategory": "NONE",
            }
        },
        "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
    }
    resp = requests.post(
        "https://api.linkedin.com/v2/ugcPosts",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "X-Restli-Protocol-Version": "2.0.0"},
        json=payload,
        timeout=25,
    )
    if resp.status_code < 300:
        return True, "posted", resp.headers.get("x-restli-id")
    return False, f"linkedin_{resp.status_code}:{resp.text[:160]}", None


def _post_craigslist(body: str) -> tuple[bool, str, str | None]:
    """Craigslist has no public post API — store for manual posting."""
    return False, "craigslist_manual_post_required", None


def publish_post(platform: str, content: str) -> tuple[bool, str, str | None]:
    platform = platform.lower()
    title = content.split("\n", 1)[0][:120]
    if platform == "reddit":
        return _post_reddit(title, content)
    if platform == "twitter":
        return _post_twitter(content)
    if platform == "linkedin":
        return _post_linkedin(content)
    if platform == "craigslist":
        return _post_craigslist(content)
    return False, "unknown_platform", None


def run_scheduled_social_posts() -> dict:
    max_per = int(os.getenv("SOCIAL_POSTS_PER_PLATFORM_DAILY", "5") or "5")
    min_per = int(os.getenv("SOCIAL_POSTS_PER_PLATFORM_MIN", "3") or "3")
    target = random.randint(min_per, max_per) if max_per >= min_per else max_per
    report: dict = {"platforms": {}, "posted": 0}

    with get_session() as session:
        for platform in PLATFORMS:
            today = _posts_today(session, platform)
            if today >= target:
                report["platforms"][platform] = {"skipped": True, "reason": "daily_cap", "today": today}
                continue
            content = generate_post_copy(platform)
            row = SocialPost(platform=platform, content=content, checkout_url=CHECKOUT_URL, status="generated")
            session.add(row)
            session.flush()
            ok, info, ext_id = publish_post(platform, content)
            if ok:
                row.status = "posted"
                row.external_id = ext_id
                row.posted_at = datetime.now(timezone.utc)
                report["posted"] += 1
            elif info == "craigslist_manual_post_required":
                row.status = "pending_manual"
                row.error = "Post saved for manual Craigslist upload"
            else:
                row.status = "failed"
                row.error = info
            session.add(row)
            report["platforms"][platform] = {"ok": ok, "info": info, "post_id": row.id}
        session.commit()

    try:
        log_system_event(
            source="social_outreach",
            action="scheduled_run",
            detail=f"posted={report['posted']}",
            level="info",
        )
    except Exception:
        pass
    return report


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    import json

    print(json.dumps(run_scheduled_social_posts(), indent=2))

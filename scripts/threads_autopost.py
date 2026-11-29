#!/usr/bin/env python3
"""
Threads auto-post for ComInc. — run by the `threads-autopost` scheduled task.

One run does, in order:
1. Refresh the long-lived token if fewer than 30 days remain
   (THREADS_TOKEN_EXPIRES_AT in .env; written by threads_auth.py).
2. Publish ONE post: the "ready" post with the lowest post_number whose
   scheduled time (JST) has passed. Missed posts go out one per run.
3. List replies on the 10 most recent posts of the account.

Exit code 0 means the run worked (including "nothing due"). Anything else is a
failure the scheduled task must report; an expired token (code 190) exits 2.

Usage:
    python -X utf8 scripts/threads_autopost.py
    python -X utf8 scripts/threads_autopost.py --dry-run   # no posts, no writes

The access token is never printed.
"""

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from threads_auth import (
    ENV_PATH,
    GRAPH_BASE,
    TOKEN_EXPIRED_CODE,
    ThreadsAPIError,
    expires_at_from,
    http_get,
    http_post,
    load_env,
    save_env,
)

API = f"{GRAPH_BASE}/v1.0"
JST = timezone(timedelta(hours=9))
SERIES_PATH = Path(__file__).resolve().parent.parent / "data" / "content" / "threads_intro_series.json"
REFRESH_WHEN_DAYS_LEFT = 30
RECENT_POSTS_FOR_REPLIES = 10
EXIT_ERROR = 1
EXIT_TOKEN_EXPIRED = 2


class Fatal(Exception):
    """Stops the run with a clear message and a non-zero exit code."""

    def __init__(self, message, exit_code=EXIT_ERROR):
        self.exit_code = exit_code
        super().__init__(message)


def now_jst():
    return datetime.now(JST)


# ---------------------------------------------------------------------------
# Token
# ---------------------------------------------------------------------------

def check_token(token):
    """Confirm the token works; returns the account's username."""
    me = http_get(f"{API}/me", {"fields": "id,username", "access_token": token})
    return me.get("username", "?")


def maybe_refresh_token(env, dry_run):
    """Refresh the token when < 30 days remain (or the expiry is unknown).

    Returns the token to use for the rest of the run.
    """
    token = env["THREADS_ACCESS_TOKEN"]
    raw = env.get("THREADS_TOKEN_EXPIRES_AT")
    if raw:
        expires_at = datetime.fromisoformat(raw)
        days_left = (expires_at - datetime.now(timezone.utc)).total_seconds() / 86400
        print(f"Token expires {expires_at.astimezone(JST):%Y-%m-%d %H:%M} JST ({days_left:.0f} days left).")
        if days_left >= REFRESH_WHEN_DAYS_LEFT:
            return token
    else:
        print("Token expiry unknown (THREADS_TOKEN_EXPIRES_AT not in .env); refreshing to learn it.")

    if dry_run:
        print("[dry-run] Would refresh the token now.")
        return token

    try:
        data = http_get(f"{GRAPH_BASE}/refresh_access_token",
                        {"grant_type": "th_refresh_token", "access_token": token})
    except ThreadsAPIError as e:
        if e.code == TOKEN_EXPIRED_CODE:
            raise  # handled by main() as an expired token
        # A token issued < 24h ago cannot be refreshed yet; it still works.
        print(f"WARNING: token refresh failed ({e}); continuing with the current token.")
        return token

    new_expiry = expires_at_from(data.get("expires_in", 5184000))
    save_env(ENV_PATH, {"THREADS_ACCESS_TOKEN": data["access_token"],
                        "THREADS_TOKEN_EXPIRES_AT": new_expiry})
    print(f"Token refreshed; new expiry {new_expiry} saved to .env.")
    return data["access_token"]


# ---------------------------------------------------------------------------
# Posting
# ---------------------------------------------------------------------------

def load_series():
    with open(SERIES_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_series(posts):
    with open(SERIES_PATH, "w", encoding="utf-8") as f:
        json.dump(posts, f, ensure_ascii=False, indent=2)
        f.write("\n")


def scheduled_at(post):
    stamp = f"{post['scheduled_date']} {post.get('scheduled_time', '00:00')}"
    return datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=JST)


def next_due_post(posts, now):
    """The lowest-numbered "ready" post, if its scheduled time has passed."""
    ready = [p for p in posts if p.get("status") == "ready"]
    if not ready:
        return None, "No ready posts left in the series."
    nxt = min(ready, key=lambda p: p["post_number"])
    when = scheduled_at(nxt)
    if when > now:
        return None, f"Next post #{nxt['post_number']} is scheduled for {when:%Y-%m-%d %H:%M} JST; nothing due yet."
    return nxt, None


def publish(user_id, token, text):
    """Create a text container, wait, publish. Returns the Threads post id."""
    container = http_post(f"{API}/{user_id}/threads",
                          {"media_type": "TEXT", "text": text, "access_token": token})
    time.sleep(3)
    result = http_post(f"{API}/{user_id}/threads_publish",
                       {"creation_id": container["id"], "access_token": token})
    return result["id"]


def post_next(posts, user_id, token, dry_run):
    post, reason = next_due_post(posts, now_jst())
    if post is None:
        print(f"No posts due right now. {reason}")
        return
    n = post["post_number"]
    print(f"Next post: #{n} by {post.get('author', '?')} (scheduled {scheduled_at(post):%Y-%m-%d %H:%M} JST)")
    print("-" * 40)
    print(post["content"])
    print("-" * 40)
    if dry_run:
        print(f"[dry-run] Would publish post #{n} now.")
        return

    post_id = publish(user_id, token, post["content"])
    post["status"] = "published"
    post["published_at"] = now_jst().replace(microsecond=0).isoformat()
    post["threads_post_id"] = post_id
    save_series(posts)
    print(f"Published post #{n} (threads_post_id {post_id}); series file updated.")


# ---------------------------------------------------------------------------
# Replies
# ---------------------------------------------------------------------------

def report_replies(user_id, token):
    recent = http_get(f"{API}/{user_id}/threads", {
        "fields": "id,text,timestamp",
        "limit": RECENT_POSTS_FOR_REPLIES,
        "access_token": token,
    }).get("data", [])

    found = 0
    for item in recent:
        try:
            replies = http_get(f"{API}/{item['id']}/replies", {
                "fields": "id,text,username,timestamp",
                "access_token": token,
            }).get("data", [])
        except ThreadsAPIError:
            continue
        if not replies:
            continue
        label = (item.get("text") or "").replace("\n", " ")[:20]
        print(f"\nReplies on「{label}」:")
        for r in replies:
            ts = datetime.strptime(r["timestamp"], "%Y-%m-%dT%H:%M:%S%z").astimezone(JST)
            print(f"  @{r.get('username', '?')} {ts:%m/%d %H:%M} JST: {r.get('text', '')}")
            found += 1

    if not found:
        print(f"\nNo replies on the {len(recent)} most recent posts.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(dry_run):
    env = load_env(ENV_PATH)
    token, user_id = env.get("THREADS_ACCESS_TOKEN"), env.get("THREADS_USER_ID")
    if not token or not user_id:
        raise Fatal(f"THREADS_ACCESS_TOKEN / THREADS_USER_ID missing in {ENV_PATH}. "
                    "Run: python -X utf8 scripts/threads_auth.py")

    print(f"Threads auto-post — {now_jst():%Y-%m-%d %H:%M} JST" + ("  [DRY RUN]" if dry_run else ""))
    token = maybe_refresh_token(env, dry_run)
    print(f"Token OK (account @{check_token(token)}).")
    post_next(load_series(), user_id, token, dry_run)
    report_replies(user_id, token)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--dry-run", action="store_true",
                        help="check the token and show the next post; publish and write nothing")
    args = parser.parse_args()

    try:
        run(args.dry_run)
    except ThreadsAPIError as e:
        if e.code == TOKEN_EXPIRED_CODE:
            print(f"ERROR: Threads access token is expired or invalid ({e}).\n"
                  "Nothing was posted. Re-issue it with: python -X utf8 scripts/threads_auth.py",
                  file=sys.stderr)
            sys.exit(EXIT_TOKEN_EXPIRED)
        print(f"ERROR: Threads API call failed: {e}. Nothing more was done.", file=sys.stderr)
        sys.exit(EXIT_ERROR)
    except Fatal as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(e.exit_code)
    except Exception as e:  # network errors, bad JSON, etc.
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(EXIT_ERROR)


if __name__ == "__main__":
    main()

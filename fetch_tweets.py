"""
Fetch tweets directly from the Twitter/X API v2 (no archive needed).

This is an alternative to :mod:`parse_archive` for users who do not have a
downloaded data export.  It pulls a user's timeline via the v2 ``GET
/users/:id/tweets`` endpoint, handling pagination and rate-limit back-off
automatically.

Usage::

    python fetch_tweets.py --username <handle>
    python fetch_tweets.py --user-id <id>
"""
import argparse
import json
import time
from pathlib import Path

import requests
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, MofNCompleteColumn

from settings import load_config, get_bearer_headers

# Twitter API v2 base URL used by all requests in this module.
API_BASE = "https://api.twitter.com/2"


def get_user_id(username: str, headers: dict) -> str:
    """Resolve a Twitter @handle to a numeric user ID via the v2 API.

    Args:
        username: The Twitter handle **without** the leading ``@``.
        headers: HTTP headers containing the Bearer token authorization.

    Returns:
        str: The numeric user ID as a string.

    Raises:
        requests.HTTPError: If the API returns a non-2xx status code
            (e.g. the username does not exist).
    """
    resp = requests.get(f"{API_BASE}/users/by/username/{username}", headers=headers)
    resp.raise_for_status()
    return resp.json()["data"]["id"]


def fetch_user_tweets(user_id: str, config: dict) -> list[dict]:
    """Fetch tweets for *user_id* using the v2 API with automatic pagination.

    Paginates through the user's timeline until either *max_tweets* (from
    config) have been collected or no more pages are available.  Replies
    and retweets can be excluded via the ``fetch`` section of the config.

    Rate-limit responses (HTTP 429) are handled by sleeping until the
    ``x-rate-limit-reset`` timestamp, so the function is safe to call
    without external throttling.

    Args:
        user_id: The numeric Twitter user ID (as a string).
        config: The full configuration dictionary from :func:`settings.load_config`.

    Returns:
        list[dict]: Up to *max_tweets* tweet dictionaries, each containing:
            - ``id`` (str)
            - ``created_at`` (str)
            - ``full_text`` (str)
            - ``in_reply_to_screen_name`` (str | None)
            - ``in_reply_to_status_id`` (str | None)
            - ``retweet_count`` (int)
            - ``favorite_count`` (int)
    """
    headers = get_bearer_headers(config)
    fetch_cfg = config["fetch"]
    max_tweets = fetch_cfg["max_tweets"]
    include_replies = fetch_cfg["include_replies"]
    include_retweets = fetch_cfg["include_retweets"]

    console = Console()
    all_tweets = []
    pagination_token = None

    # Build the exclusion list based on config preferences.
    excludes = []
    if not include_replies:
        excludes.append("replies")
    if not include_retweets:
        excludes.append("retweets")

    params = {
        "max_results": 100,  # v2 API maximum per page
        "tweet.fields": "created_at,public_metrics,in_reply_to_user_id,conversation_id,referenced_tweets",
        "user.fields": "username",
        # Expansions cause the API to include referenced user objects in the
        # "includes" section so we can map user IDs to screen names.
        "expansions": "in_reply_to_user_id,referenced_tweets.id",
    }
    if excludes:
        params["exclude"] = ",".join(excludes)

    with Progress(SpinnerColumn(), TextColumn("{task.description}"), MofNCompleteColumn(), console=console) as progress:
        task = progress.add_task("Fetching tweets...", total=max_tweets)

        while len(all_tweets) < max_tweets:
            if pagination_token:
                params["pagination_token"] = pagination_token

            resp = requests.get(
                f"{API_BASE}/users/{user_id}/tweets",
                headers=headers,
                params=params,
            )

            # Handle Twitter rate limiting by sleeping until the reset window.
            if resp.status_code == 429:
                reset = int(resp.headers.get("x-rate-limit-reset", time.time() + 60))
                # Ensure at least 10s wait to avoid tight retry loops if the
                # header is missing or already in the past.
                wait = max(reset - int(time.time()), 10)
                console.print(f"[yellow]Rate limited, waiting {wait}s...[/]")
                time.sleep(wait)
                continue

            resp.raise_for_status()
            data = resp.json()

            # The "includes" section carries expanded user objects so we can
            # resolve in_reply_to_user_id to a human-readable username.
            includes = data.get("includes", {})
            user_lookup = {u["id"]: u["username"] for u in includes.get("users", [])}

            tweets = data.get("data", [])
            if not tweets:
                break

            for t in tweets:
                metrics = t.get("public_metrics", {})

                # v2 represents reply relationships through referenced_tweets
                # rather than a simple field, so we need to search for the
                # "replied_to" entry to get the parent tweet ID.
                reply_to_tweet_id = None
                for ref in t.get("referenced_tweets", []):
                    if ref["type"] == "replied_to":
                        reply_to_tweet_id = ref["id"]
                        break

                all_tweets.append({
                    "id": t["id"],
                    "created_at": t.get("created_at", ""),
                    "full_text": t.get("text", ""),
                    "in_reply_to_screen_name": user_lookup.get(t.get("in_reply_to_user_id")),
                    "in_reply_to_status_id": reply_to_tweet_id,
                    "retweet_count": metrics.get("retweet_count", 0),
                    # v2 calls it "like_count"; we normalize to "favorite_count"
                    # for consistency with the archive format.
                    "favorite_count": metrics.get("like_count", 0),
                })

            progress.update(task, completed=len(all_tweets))

            pagination_token = data.get("meta", {}).get("next_token")
            if not pagination_token:
                break

            # Small delay between pages to be a good API citizen even when
            # not rate-limited.
            time.sleep(1)

    # Trim to the exact requested maximum in case the last page pushed us over.
    return all_tweets[:max_tweets]


def main():
    """CLI entry point: parse arguments, resolve the user, and fetch tweets."""
    parser = argparse.ArgumentParser(description="Fetch tweets from Twitter API v2")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--username", help="Twitter handle (without @)")
    group.add_argument("--user-id", help="Twitter numeric user ID")
    parser.add_argument("--output", default="tweets_parsed.json")
    parser.add_argument("--max-tweets", type=int, help="Override max tweets from config")
    args = parser.parse_args()

    console = Console()
    config = load_config()

    if args.max_tweets:
        config["fetch"]["max_tweets"] = args.max_tweets

    if args.username:
        console.print(f"Looking up user @{args.username}...")
        headers = get_bearer_headers(config)
        user_id = get_user_id(args.username, headers)
        console.print(f"User ID: {user_id}")
    else:
        user_id = args.user_id

    tweets = fetch_user_tweets(user_id, config)

    Path(args.output).write_text(json.dumps(tweets, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Fetched {len(tweets)} tweets -> {args.output}[/]")


if __name__ == "__main__":
    main()

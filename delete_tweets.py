"""
Step 4: Delete tweets via the Twitter/X API v2.

Reads a ``delete_queue.json`` produced by the review step and issues
``DELETE /2/tweets/:id`` requests for each entry.  Includes automatic
retry on rate-limit (HTTP 429) responses and supports a dry-run mode
that prints what would be deleted without making any API calls.

Outputs:

- ``deleted.json`` -- list of successfully deleted tweet IDs.
- ``delete_failures.json`` -- details of any failed deletions (only
  written if there are failures).

Usage::

    python delete_tweets.py [delete_queue.json] [--dry-run]
"""
import argparse
import json
import time
from pathlib import Path

import requests
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, MofNCompleteColumn

from settings import load_config, get_twitter_auth

# Twitter API v2 tweet deletion endpoint; the tweet ID is interpolated
# into the placeholder at call time.
DELETE_URL = "https://api.twitter.com/2/tweets/{}"


def delete_with_retry(tweet_id: str, auth, max_retries: int = 3) -> requests.Response:
    """Delete a single tweet, retrying on rate-limit responses.

    If the API returns HTTP 429, the function sleeps until the time
    indicated by the ``x-rate-limit-reset`` header (with a minimum of
    10 seconds) and retries up to *max_retries* times.

    Args:
        tweet_id: The ID of the tweet to delete.
        auth: An OAuth1 auth object from :func:`settings.get_twitter_auth`.
        max_retries: Maximum number of attempts before giving up.

    Returns:
        requests.Response: The final API response.  On success the status
        code will be 200.  If all retries are exhausted on 429s, the last
        429 response is returned so the caller can handle it.
    """
    for attempt in range(max_retries):
        resp = requests.delete(DELETE_URL.format(tweet_id), auth=auth)
        if resp.status_code == 429:
            reset = int(resp.headers.get("x-rate-limit-reset", time.time() + 60))
            # Ensure a minimum wait of 10s to prevent tight retry loops when
            # the reset timestamp is missing or already in the past.
            wait = max(reset - int(time.time()), 10)
            time.sleep(wait)
            continue
        return resp
    # All retries exhausted; return the last (rate-limited) response.
    return resp


def main():
    """CLI entry point: load the delete queue and process deletions."""
    config = load_config()
    del_cfg = config["deletion"]

    parser = argparse.ArgumentParser()
    parser.add_argument("input", nargs="?", default="delete_queue.json")
    parser.add_argument("--dry-run", action="store_true", default=del_cfg["dry_run"],
                        help="Print what would be deleted without deleting")
    parser.add_argument("--no-dry-run", action="store_true", help="Override config dry_run=true")
    args = parser.parse_args()

    # --no-dry-run explicitly overrides the config/flag so the user can
    # force live deletion even when dry_run is true in config.json.
    dry_run = args.dry_run and not args.no_dry_run

    console = Console()
    queue = json.loads(Path(args.input).read_text(encoding="utf-8"))

    if not queue:
        console.print("[green]Nothing to delete!")
        return

    console.print(f"[bold]{len(queue)} tweets to delete[/]")

    if dry_run:
        console.print("[yellow]DRY RUN (set deletion.dry_run=false in config.json or use --no-dry-run)[/]\n")
        for t in queue:
            console.print(f"  [dim]WOULD DELETE[/] {t['id']}: {t.get('text', '')[:80]}")
        return

    auth = get_twitter_auth(config)
    delay = del_cfg["rate_limit_delay_seconds"]
    deleted = []
    failed = []

    with Progress(
        SpinnerColumn(), TextColumn("[progress.description]{task.description}"),
        BarColumn(), MofNCompleteColumn(), console=console
    ) as progress:
        task = progress.add_task("Deleting tweets...", total=len(queue))

        for t in queue:
            try:
                resp = delete_with_retry(t["id"], auth)
                if resp.status_code == 200:
                    deleted.append(t["id"])
                else:
                    failed.append({"id": t["id"], "status": resp.status_code, "body": resp.text})
            except Exception as e:
                failed.append({"id": t["id"], "error": str(e)})

            progress.advance(task)
            # Respect the configured delay between deletions to stay within
            # Twitter's rate limits without triggering 429s in the first place.
            time.sleep(delay)

    Path("deleted.json").write_text(json.dumps(deleted, indent=2), encoding="utf-8")
    if failed:
        Path("delete_failures.json").write_text(json.dumps(failed, indent=2), encoding="utf-8")

    console.print(f"\n[bold green]{len(deleted)} deleted[/], [bold red]{len(failed)} failed[/]")


if __name__ == "__main__":
    main()

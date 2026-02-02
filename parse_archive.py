"""
Step 1: Parse a Twitter data-export archive into clean, normalized JSON.

Twitter's data export delivers tweets inside JavaScript files (``tweets.js``,
``tweets-part1.js``, etc.) that assign a JSON array to a global variable.
This script strips the JS wrapper, extracts the tweet objects, and writes a
single ``tweets_parsed.json`` file ready for downstream analysis.

Supports multi-part archives and automatic discovery of tweet files inside
an archive directory.

Usage::

    python parse_archive.py <path_to_tweets.js_or_directory> [output.json]
"""
import sys
import json
import re
from pathlib import Path


def parse_tweets_js(filepath: Path) -> list[dict]:
    """Parse a single Twitter archive JS file into a list of tweet dicts.

    The archive JS files start with a variable assignment like
    ``window.YTD.tweets.Part0 = [`` followed by a JSON array.  This function
    strips that prefix with a regex so the remainder can be parsed as JSON.

    Each tweet object is normalized to a flat dictionary with consistent keys
    regardless of which archive format version produced the file.

    Args:
        filepath: Absolute or relative path to a ``tweets*.js`` file.

    Returns:
        list[dict]: A list of tweet dictionaries, each containing:
            - ``id`` (str): The tweet's unique identifier.
            - ``created_at`` (str): Original timestamp string.
            - ``full_text`` (str): The complete tweet text.
            - ``in_reply_to_screen_name`` (str | None): Handle being replied to.
            - ``in_reply_to_status_id`` (str | None): Tweet ID being replied to.
            - ``retweet_count`` (int): Number of retweets.
            - ``favorite_count`` (int): Number of likes.

    Raises:
        json.JSONDecodeError: If the JS payload is not valid JSON after
            stripping the variable assignment prefix.
    """
    raw = filepath.read_text(encoding="utf-8")
    # Strip the JS variable assignment that precedes the JSON array.
    # Handles both "window.YTD.tweets.Part0 = [" (newer exports)
    # and "Grailbird.data.tweets = [" (older exports).
    raw = re.sub(r"^.*?=\s*", "", raw, count=1)
    data = json.loads(raw)

    tweets = []
    for entry in data:
        # Newer archives nest the tweet under a "tweet" key; older ones
        # put fields directly on the entry object.
        t = entry.get("tweet", entry)
        tweets.append({
            "id": str(t.get("id_str", t.get("id", ""))),
            "created_at": t.get("created_at", ""),
            # Prefer full_text (extended tweets) over truncated text field.
            "full_text": t.get("full_text", t.get("text", "")),
            "in_reply_to_screen_name": t.get("in_reply_to_screen_name"),
            "in_reply_to_status_id": t.get("in_reply_to_status_id_str"),
            "retweet_count": int(t.get("retweet_count", 0)),
            "favorite_count": int(t.get("favorite_count", 0)),
        })
    return tweets


def find_tweet_files(path: Path) -> list[Path]:
    """Locate all tweet JS files within the given path.

    If *path* is a single file it is returned directly.  If it is a
    directory the function searches for ``tweets*.js`` at the top level
    and, if nothing is found, inside a ``data/`` subfolder (which is the
    standard structure of a Twitter data export zip).

    Args:
        path: A path to either a single ``.js`` file or an archive directory.

    Returns:
        list[Path]: Sorted list of discovered tweet JS file paths.
            May be empty if no matching files are found.
    """
    if path.is_file():
        return [path]
    # Directory: look for tweets.js and tweets-partN.js
    files = sorted(path.glob("tweets*.js"))
    if not files:
        # Check inside data/ subfolder (common archive structure)
        files = sorted(path.glob("data/tweets*.js"))
    return files


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python parse_archive.py <tweets.js or archive directory> [output.json]")
        sys.exit(1)

    src = Path(sys.argv[1])
    dst = sys.argv[2] if len(sys.argv) > 2 else "tweets_parsed.json"

    files = find_tweet_files(src)
    if not files:
        print(f"No tweet JS files found at: {src}")
        sys.exit(1)

    all_tweets = []
    for f in files:
        print(f"Parsing {f.name}...")
        all_tweets.extend(parse_tweets_js(f))

    # Deduplicate by tweet ID because multi-part archives can overlap at
    # the boundaries, producing duplicate entries.
    seen = set()
    unique = []
    for t in all_tweets:
        if t["id"] not in seen:
            seen.add(t["id"])
            unique.append(t)

    Path(dst).write_text(json.dumps(unique, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Parsed {len(unique)} tweets from {len(files)} file(s) -> {dst}")

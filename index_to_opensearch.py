"""
Optional: Index analyzed tweets into OpenSearch for search and dashboarding.

Useful for building Kibana/OpenSearch Dashboards visualizations of
classification results, tracking deletion history, and searching tweet
text across the full corpus.

Uses the OpenSearch ``_bulk`` API for efficient batch indexing, with
documents keyed by tweet ID so re-runs perform upserts rather than
creating duplicates.

Usage::

    python index_to_opensearch.py [all_results.json]
"""
import json
import sys
import warnings
from pathlib import Path

import requests
import urllib3
from rich.console import Console

from settings import load_config

# Suppress InsecureRequestWarning when connecting to localhost OpenSearch
# instances that use self-signed TLS certificates.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Number of documents to send per _bulk request.  500 keeps the payload
# size reasonable while minimizing round-trips.
BULK_CHUNK_SIZE = 500


def ensure_index(url: str, index: str, auth: tuple) -> None:
    """Create the OpenSearch index with an explicit mapping if it does not exist.

    The mapping defines field types so that:
    - ``created_at`` is parsed as a date (supporting Twitter's unusual format).
    - ``category`` is a keyword for exact-match aggregations.
    - ``full_text`` is analyzed text for full-text search.
    - ``deleted`` is a boolean flag for tracking deletion status.

    Args:
        url: The OpenSearch cluster URL (e.g. ``https://localhost:9200``).
        index: The target index name.
        auth: A ``(username, password)`` tuple for HTTP basic auth.
    """
    resp = requests.head(f"{url}/{index}", auth=auth, verify=False)
    if resp.status_code == 404:
        mapping = {
            "mappings": {
                "properties": {
                    "id": {"type": "keyword"},
                    "full_text": {"type": "text"},
                    "created_at": {
                        "type": "date",
                        # Support multiple date formats because Twitter's
                        # archive uses "EEE MMM dd HH:mm:ss Z yyyy" while
                        # the v2 API returns ISO 8601.
                        "format": "EEE MMM dd HH:mm:ss Z yyyy||strict_date_optional_time||epoch_millis",
                    },
                    "category": {"type": "keyword"},
                    "confidence": {"type": "float"},
                    "reason": {"type": "text"},
                    "in_reply_to_screen_name": {"type": "keyword"},
                    "deleted": {"type": "boolean"},
                }
            }
        }
        requests.put(f"{url}/{index}", json=mapping, auth=auth, verify=False)


def bulk_index(tweets: list[dict], url: str, index: str, auth: tuple) -> tuple[int, int]:
    """Index tweets into OpenSearch using the ``_bulk`` API in chunks.

    Each tweet is indexed (or updated) using its ``id`` field as the
    document ``_id``, so re-indexing the same data is idempotent.

    Args:
        tweets: List of tweet dicts to index. Each must contain an ``id`` key.
        url: The OpenSearch cluster URL.
        index: The target index name.
        auth: A ``(username, password)`` tuple for HTTP basic auth.

    Returns:
        tuple[int, int]: A ``(success_count, error_count)`` pair summed
        across all chunks.
    """
    total_ok = 0
    total_err = 0

    for i in range(0, len(tweets), BULK_CHUNK_SIZE):
        chunk = tweets[i:i + BULK_CHUNK_SIZE]
        # Build NDJSON body: each document requires two lines -- an action
        # line specifying the index and _id, then the document source.
        bulk_lines = []
        for t in chunk:
            bulk_lines.append(json.dumps({"index": {"_index": index, "_id": t["id"]}}))
            bulk_lines.append(json.dumps(t))
        # The _bulk API requires a trailing newline after the last line.
        body = "\n".join(bulk_lines) + "\n"

        resp = requests.post(
            f"{url}/_bulk",
            data=body,
            headers={"Content-Type": "application/x-ndjson"},
            auth=auth,
            verify=False,
        )
        result = resp.json()
        # Count per-item errors reported in the bulk response.
        errors = sum(1 for item in result.get("items", []) if item.get("index", {}).get("error"))
        total_ok += len(chunk) - errors
        total_err += errors

    return total_ok, total_err


def main():
    """CLI entry point: load results and index them into OpenSearch."""
    config = load_config()
    os_cfg = config["opensearch"]

    if not os_cfg["enabled"]:
        print("OpenSearch indexing disabled in config.json")
        return

    src = sys.argv[1] if len(sys.argv) > 1 else "all_results.json"
    console = Console()
    tweets = json.loads(Path(src).read_text(encoding="utf-8"))

    url = os_cfg["url"]
    index = os_cfg["index"]
    auth = (os_cfg["username"], os_cfg["password"])

    ensure_index(url, index, auth)

    ok, err = bulk_index(tweets, url, index, auth)
    console.print(f"Indexed {ok} tweets, {err} errors (in chunks of {BULK_CHUNK_SIZE})")
    console.print(f"Search at: {url}/{index}/_search")


if __name__ == "__main__":
    main()

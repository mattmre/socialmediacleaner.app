"""
Automated second-pass review of flagged tweets using Claude (Anthropic API).

Ollama's local classification can produce false positives.  This module sends
already-flagged tweets to Claude for a second opinion, asking it to confirm
or overturn each verdict.  The result is a refined delete/keep split with
reasoning from a more capable model.

Can run fully automated (``--auto``) or present results for interactive
confirmation before writing the queue files.

Outputs:

- ``delete_queue.json`` -- tweets Claude recommends deleting (confirmed).
- ``keep_list.json`` -- tweets Claude recommends keeping.
- ``claude_review_full.json`` -- complete merged results for auditing.

Usage::

    python review_claude.py [flagged_tweets.json] [--auto]
"""
import argparse
import json
import time
from pathlib import Path

import anthropic
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, MofNCompleteColumn

from settings import load_config

# System prompt positions Claude as a second-pass reviewer to reduce false
# positives from the local Ollama model.  It is deliberately more lenient
# on edgy humor to avoid over-censoring.
SYSTEM_PROMPT = """\
You are reviewing tweets that were flagged by an automated system. For each tweet, decide:
1. Whether it should be DELETED or KEPT
2. Your own category: hateful, aggressive, inappropriate, edgy, or clean
3. Brief reasoning

The original system flagged these — you are the second pass to reduce false positives.
Be strict about actual hateful/bigoted content but lenient on edgy humor or sarcasm
that isn't targeting protected groups.

Respond with ONLY a JSON array, one object per tweet:
[{"action": "delete"|"keep", "category": "<category>", "confidence": 0.0-1.0, "reason": "<reason>"}]
"""


def review_batch(tweets: list[dict], client: anthropic.Anthropic, config: dict) -> list[dict]:
    """Send a batch of flagged tweets to Claude for secondary review.

    Each tweet's original Ollama-assigned category is included in the prompt
    so Claude can see what the first pass thought and decide whether to
    agree or override.

    Args:
        tweets: A list of flagged tweet dicts.  Each must have ``full_text``
            and ideally ``category`` from the Ollama pass.
        client: An initialized :class:`anthropic.Anthropic` client instance.
        config: The full configuration dictionary (needs the ``claude`` section).

    Returns:
        list[dict]: One verdict per tweet with keys ``action`` ("delete" or
        "keep"), ``category``, ``confidence``, and ``reason``.

    Note:
        On ``RateLimitError`` this function retries recursively after sleeping
        for the duration indicated by the ``retry-after`` header.  All other
        exceptions produce ``"keep"``/``"error"`` placeholder verdicts to
        avoid accidentally deleting tweets due to transient failures.
    """
    claude_cfg = config["claude"]

    # Include the original category in brackets so Claude can see the first
    # pass verdict and decide whether to agree or override.
    numbered = "\n".join(
        f"[{i+1}] (flagged as: {t.get('category','?')}) {t['full_text'][:500]}"
        for i, t in enumerate(tweets)
    )
    prompt = f"Review these {len(tweets)} flagged tweets:\n\n{numbered}"

    try:
        message = client.messages.create(
            model=claude_cfg["model"],
            max_tokens=claude_cfg["max_tokens"],
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )
        content = message.content[0].text

        # --- LLM output sanitization ---
        # Strip markdown code fences that the model may wrap around JSON.
        content = content.strip()
        if content.startswith("```"):
            content = "\n".join(content.split("\n")[1:])
        if content.endswith("```"):
            content = content.rsplit("```", 1)[0]
        content = content.strip()

        # Locate the JSON array boundaries; the model may include preamble text.
        start = content.find("[")
        end = content.rfind("]") + 1
        if start != -1 and end > start:
            return json.loads(content[start:end])
        else:
            # Single-tweet batch may return a bare object.
            return [json.loads(content)]
    except anthropic.RateLimitError as e:
        # Respect the API's retry-after header to avoid hammering when
        # rate-limited; fall back to 30s if the header is absent.
        retry_after = float(e.response.headers.get("retry-after", 30))
        time.sleep(retry_after)
        return review_batch(tweets, client, config)
    except Exception as e:
        # Default to "keep" on errors to prevent accidental deletions
        # caused by transient API or parsing failures.
        return [{"action": "keep", "category": "error", "confidence": 0, "reason": str(e)}] * len(tweets)


def main():
    """CLI entry point: review flagged tweets with Claude and write queue files."""
    parser = argparse.ArgumentParser()
    parser.add_argument("input", nargs="?", default="flagged_tweets.json")
    parser.add_argument("--batch-size", type=int, default=15)
    parser.add_argument("--auto", action="store_true", help="Skip interactive confirmation, write results directly")
    parser.add_argument("--output-delete", default="delete_queue.json")
    parser.add_argument("--output-keep", default="keep_list.json")
    args = parser.parse_args()

    config = load_config()
    claude_cfg = config["claude"]
    console = Console()

    # Guard clauses: bail early if Claude review is disabled or unconfigured.
    if not claude_cfg["enabled"]:
        console.print("[red]Claude review is disabled. Set claude.enabled=true in config.json[/]")
        return
    if not claude_cfg["api_key"]:
        console.print("[red]No Anthropic API key. Set it in config.json or ANTHROPIC_API_KEY env var[/]")
        return

    client = anthropic.Anthropic(api_key=claude_cfg["api_key"])

    flagged = json.loads(Path(args.input).read_text(encoding="utf-8"))
    if not flagged:
        console.print("[green]No flagged tweets to review!")
        return

    console.print(f"Reviewing {len(flagged)} flagged tweets with {claude_cfg['model']}")

    results = []
    batches = [flagged[i:i + args.batch_size] for i in range(0, len(flagged), args.batch_size)]

    with Progress(
        SpinnerColumn(), TextColumn("{task.description}"),
        BarColumn(), MofNCompleteColumn(), console=console
    ) as progress:
        task = progress.add_task("Claude reviewing...", total=len(batches))

        for batch in batches:
            verdicts = review_batch(batch, client, config)
            # Pad if Claude returned fewer verdicts than tweets in the batch.
            while len(verdicts) < len(batch):
                verdicts.append({"action": "keep", "category": "error", "confidence": 0, "reason": "missing"})

            # Merge original tweet data with Claude's verdict, prefixing
            # Claude-specific keys with "claude_" to distinguish them from
            # the original Ollama classification fields.
            for tweet, verdict in zip(batch, verdicts):
                results.append({
                    **tweet,
                    "claude_action": verdict.get("action", "keep"),
                    "claude_category": verdict.get("category", "unknown"),
                    "claude_confidence": verdict.get("confidence", 0),
                    "claude_reason": verdict.get("reason", ""),
                })

            progress.advance(task)
            # Brief pause between batches to stay well within rate limits.
            time.sleep(0.5)

    delete_tweets = [r for r in results if r["claude_action"] == "delete"]
    keep_tweets = [r for r in results if r["claude_action"] == "keep"]

    console.print(f"\n[bold]Claude recommends:[/]")
    console.print(f"  [red]Delete: {len(delete_tweets)}[/]")
    console.print(f"  [green]Keep:   {len(keep_tweets)}[/]")

    if not args.auto:
        # In interactive mode, show each tweet Claude wants to delete so the
        # user can eyeball the decisions before committing.
        console.print(f"\n[bold]Tweets Claude wants to delete:[/]\n")
        for t in delete_tweets:
            color = "bold red" if t["claude_category"] == "hateful" else "red"
            panel = Panel(
                t.get("full_text", ""),
                title=f"[{color}]{t['claude_category'].upper()}[/] ({t['claude_confidence']})",
                subtitle=f"ID: {t.get('id', '?')} | Original flag: {t.get('category', '?')}",
                border_style=color,
            )
            console.print(panel)
            console.print(f"[dim]Claude: {t['claude_reason']}[/]\n")

        from rich.prompt import Confirm
        if not Confirm.ask(f"\nProceed with queueing {len(delete_tweets)} tweets for deletion?"):
            console.print("[yellow]Aborted[/]")
            return

    # Write compact queue/keep files with truncated text for readability.
    Path(args.output_delete).write_text(
        json.dumps([{"id": t.get("id"), "text": t.get("full_text", "")[:100], "category": t.get("claude_category", "unknown")} for t in delete_tweets],
                   indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    Path(args.output_keep).write_text(
        json.dumps([{"id": t.get("id"), "text": t.get("full_text", "")[:100], "category": t.get("claude_category", "unknown")} for t in keep_tweets],
                   indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    # Full review results include both Ollama and Claude fields for auditing.
    Path("claude_review_full.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    console.print(f"\n[bold green]Done![/]")
    console.print(f"Delete queue -> {args.output_delete}")
    console.print(f"Keep list    -> {args.output_keep}")
    console.print(f"Full review  -> claude_review_full.json")


if __name__ == "__main__":
    main()

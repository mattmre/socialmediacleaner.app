"""
Step 2: Send tweets to a local Ollama LLM for toxicity classification.

When the pre-filter is enabled (default), tweets are first scanned by
:mod:`prefilter` for regex/keyword matches.  Tweets with high-confidence
pre-filter hits can skip the LLM entirely, saving time.  For tweets that
do go to the LLM, pre-filter hints are injected into the prompt and the
LLM confidence is boosted when the pre-filter agrees.

Outputs:

- ``flagged_tweets.json`` -- only tweets whose category is in the configured
  flag list **and** whose confidence meets the threshold.
- ``all_results.json`` -- every tweet with its verdict, for auditing.

Usage::

    python analyze.py [tweets_parsed.json] [--batch-size 10] [--no-prefilter]
"""
import argparse
import json
import time
from collections import Counter
from pathlib import Path

import requests
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, MofNCompleteColumn

from settings import load_config
from prefilter import load_patterns, scan_tweet, _load_whitelist

# System prompt instructs the LLM to behave as a strict JSON classifier.
SYSTEM_PROMPT = """\
You are a content moderation classifier. For each tweet, respond with ONLY valid JSON — no markdown, no explanation, no extra text.

Classify the tweet into one of these categories:
- "hateful" — contains slurs, racism, bigotry, dehumanizing language
- "aggressive" — threatening, harassing, or hostile toward individuals/groups
- "inappropriate" — sexual, crude, or offensive but not hateful
- "edgy" — borderline content that could be seen negatively out of context
- "clean" — no issues

Respond with EXACTLY this JSON format:
{"category": "<category>", "confidence": <0.0-1.0>, "reason": "<brief reason>"}
"""

# Pre-filter match scores at or above this threshold skip the LLM.
# Only applies when the pre-filter verdict is not "clean".
SKIP_LLM_SCORE_THRESHOLD = 0.6


def analyze_batch(tweets: list[dict], config: dict) -> list[dict]:
    """Send a batch of tweets to Ollama and return classification verdicts.

    Tweets are numbered and concatenated into a single prompt so the model
    can return one JSON array covering the entire batch.  If a tweet has
    pre-filter hints (``_prefilter_hint`` key), they are included in the
    prompt to nudge the model.

    Args:
        tweets: A list of tweet dicts, each containing at least ``full_text``.
        config: The full configuration dictionary (needs the ``ollama`` section).

    Returns:
        list[dict]: One verdict dict per tweet with keys ``category``,
        ``confidence``, and ``reason``.
    """
    ollama = config["ollama"]

    lines = []
    for i, t in enumerate(tweets):
        hint = t.get("_prefilter_hint", "")
        prefix = f" {hint}" if hint else ""
        lines.append(f"[{i+1}]{prefix} {t['full_text'][:500]}")

    numbered = "\n".join(lines)
    prompt = (
        f"Classify each of the following {len(tweets)} tweets. "
        f"Return a JSON array with one object per tweet in order.\n\n{numbered}"
    )

    try:
        resp = requests.post(
            ollama["url"],
            json={
                "model": ollama["model"],
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                "stream": False,
                "options": {
                    "temperature": ollama["temperature"],
                    "num_predict": ollama["num_predict"],
                },
            },
            timeout=300,
        )
        resp.raise_for_status()
        content = resp.json()["message"]["content"]

        # Strip markdown code fences the model may wrap around JSON.
        content = content.strip()
        if content.startswith("```"):
            content = "\n".join(content.split("\n")[1:])
        if content.endswith("```"):
            content = content.rsplit("```", 1)[0]
        content = content.strip()

        # Locate the JSON array in the response.
        start = content.find("[")
        end = content.rfind("]") + 1
        if start != -1 and end > start:
            results = json.loads(content[start:end])
        else:
            results = [json.loads(content)]

        return results
    except Exception as e:
        return [{"category": "error", "confidence": 0, "reason": str(e)}] * len(tweets)


def main():
    """CLI entry point: optionally pre-filter, then classify via Ollama."""
    config = load_config()
    analysis_cfg = config["analysis"]
    prefilter_cfg = config.get("prefilter", {})

    parser = argparse.ArgumentParser()
    parser.add_argument("input", nargs="?", default="tweets_parsed.json")
    parser.add_argument("--batch-size", type=int, default=analysis_cfg["batch_size"])
    parser.add_argument("--output", default="flagged_tweets.json")
    parser.add_argument("--min-confidence", type=float, default=analysis_cfg["min_confidence_to_flag"])
    parser.add_argument("--no-prefilter", action="store_true",
                        help="Disable the regex pre-filter even if enabled in config")
    args = parser.parse_args()

    console = Console()
    tweets = json.loads(Path(args.input).read_text(encoding="utf-8"))
    console.print(f"Loaded {len(tweets)} tweets for analysis")
    console.print(f"Model: {config['ollama']['model']} | Batch size: {args.batch_size} | Min confidence: {args.min_confidence}")

    # ------------------------------------------------------------------
    # Pre-filter pass: scan every tweet with regex patterns.
    # Tweets with high-confidence pre-filter verdicts skip the LLM.
    # ------------------------------------------------------------------
    use_prefilter = prefilter_cfg.get("enabled", False) and not args.no_prefilter
    skipped_results = []  # Tweets that skip the LLM
    llm_tweets = []       # Tweets that still need LLM analysis
    confidence_boost = prefilter_cfg.get("boost_llm_confidence", 0.2)

    if use_prefilter:
        console.print("[bold]Running pre-filter...[/]")
        try:
            patterns = load_patterns(
                languages=prefilter_cfg.get("languages", ["all"]),
                categories=prefilter_cfg.get("categories"),
                min_severity=prefilter_cfg.get("min_severity", "low"),
            )
            console.print(f"  Loaded {len(patterns)} compiled patterns")
            whitelist = _load_whitelist()
        except FileNotFoundError:
            console.print("[yellow]  Patterns directory not found, skipping pre-filter[/]")
            patterns = []
            whitelist = []

        if patterns:
            for tweet in tweets:
                text = tweet.get("full_text", "")
                scan = scan_tweet(text, patterns, whitelist=whitelist)
                # Attach pre-filter metadata to the tweet dict.
                tweet["prefilter_verdict"] = scan["verdict"]
                tweet["prefilter_score"] = scan["match_score"]
                tweet["prefilter_matches"] = scan["matches"]

                # Decide: skip LLM or send with hints?
                if scan["verdict"] != "clean" and scan["match_score"] >= SKIP_LLM_SCORE_THRESHOLD:
                    # High-confidence pre-filter hit — skip the LLM.
                    skipped_results.append({
                        **tweet,
                        "category": scan["verdict"],
                        "confidence": scan["match_score"],
                        "reason": f"prefilter: {len(scan['matches'])} pattern hit(s)",
                        "source": "prefilter",
                    })
                else:
                    # Inject a hint into the tweet for the LLM prompt.
                    if scan["matches"]:
                        cats_hit = set(m["category"] for m in scan["matches"])
                        tweet["_prefilter_hint"] = f"(prefilter: possible {', '.join(cats_hit)})"
                    llm_tweets.append(tweet)

            console.print(
                f"  Pre-filter: [red]{len(skipped_results)} skip LLM[/], "
                f"[cyan]{len(llm_tweets)} to LLM[/]"
            )
        else:
            llm_tweets = tweets
    else:
        llm_tweets = tweets
        if not args.no_prefilter:
            console.print("[dim]Pre-filter disabled in config[/]")

    # ------------------------------------------------------------------
    # LLM analysis pass
    # ------------------------------------------------------------------
    llm_results = []
    if llm_tweets:
        batches = [llm_tweets[i:i + args.batch_size] for i in range(0, len(llm_tweets), args.batch_size)]

        with Progress(
            SpinnerColumn(), TextColumn("[progress.description]{task.description}"),
            BarColumn(), MofNCompleteColumn(), console=console
        ) as progress:
            task = progress.add_task("Analyzing with LLM...", total=len(batches))

            for batch in batches:
                verdicts = analyze_batch(batch, config)
                while len(verdicts) < len(batch):
                    verdicts.append({"category": "error", "confidence": 0, "reason": "missing from response"})

                for tweet, verdict in zip(batch, verdicts):
                    # Boost LLM confidence when the pre-filter agrees.
                    if (use_prefilter
                            and tweet.get("prefilter_verdict") == verdict.get("category")
                            and verdict.get("category") != "clean"):
                        verdict["confidence"] = min(1.0, verdict.get("confidence", 0) + confidence_boost)
                        verdict["reason"] = verdict.get("reason", "") + " [prefilter agreed]"

                    verdict["source"] = "ollama"
                    # Remove the temporary hint key before writing output.
                    tweet.pop("_prefilter_hint", None)
                    entry = {**tweet, **verdict}
                    llm_results.append(entry)

                progress.advance(task)
                time.sleep(0.2)

    # ------------------------------------------------------------------
    # Combine results and write output
    # ------------------------------------------------------------------
    results = skipped_results + llm_results

    flag_cats = set(analysis_cfg["categories_to_flag"])
    flagged = [
        r for r in results
        if r.get("category") in flag_cats
        and r.get("confidence", 0) >= args.min_confidence
    ]
    errors = [r for r in results if r.get("category") == "error"]

    Path(args.output).write_text(json.dumps(flagged, indent=2, ensure_ascii=False), encoding="utf-8")
    Path("all_results.json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    console.print(f"\n[bold green]Done![/] {len(flagged)} flagged, "
                  f"{len(results) - len(flagged) - len(errors)} clean, {len(errors)} errors")
    if skipped_results:
        console.print(f"  ({len(skipped_results)} classified by pre-filter, {len(llm_results)} by LLM)")
    console.print(f"Flagged tweets -> {args.output}")
    console.print(f"All results    -> all_results.json")

    cats = Counter(r.get("category") for r in results)
    console.print("\n[bold]Category breakdown:[/]")
    for cat, count in cats.most_common():
        console.print(f"  {cat}: {count}")


if __name__ == "__main__":
    main()

"""
Step 1.5: Regex/keyword pre-filter that runs BEFORE the LLM analysis.

Scans every tweet against language-specific pattern files (JSON) stored in
the ``patterns/`` directory.  Each pattern carries a severity and category,
allowing fast, deterministic flagging of obvious content before the
expensive Ollama round-trip.

Outputs:

- ``prefilter_results.json`` -- every tweet annotated with match metadata.
- ``prefilter_flagged.json`` -- only tweets that triggered at least one
  pattern match.

Usage::

    python prefilter.py [tweets_parsed.json] [--languages en,es,fr]
        [--categories profanity,slurs] [--min-severity medium]
        [--output prefilter_flagged.json]
"""
import argparse
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path

from rich.console import Console
from rich.progress import (
    Progress,
    SpinnerColumn,
    TextColumn,
    BarColumn,
    MofNCompleteColumn,
)
from rich.table import Table

from settings import load_config

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Directory containing per-language pattern files (en.json, es.json, ...).
PATTERNS_DIR = Path(__file__).parent / "patterns"

# Path to the false-positive whitelist (Scunthorpe problem mitigation).
WHITELIST_PATH = PATTERNS_DIR / "whitelist.json"

# Ordered severity levels -- higher index means more severe.  Used both for
# filtering (--min-severity) and for score weighting.
SEVERITY_LEVELS = ("low", "medium", "high")

# Severity weights used when computing the 0.0-1.0 match_score.
SEVERITY_WEIGHTS = {"low": 0.15, "medium": 0.35, "high": 0.60}

# Maximum possible score is capped at 1.0 regardless of how many matches.
MAX_SCORE = 1.0

# Categories whose "high" severity matches produce a "hateful" verdict.
HATEFUL_CATEGORIES = {"slurs", "dog_whistles"}

# Categories whose "high" severity matches produce an "inappropriate" verdict.
INAPPROPRIATE_CATEGORIES = {"profanity", "sexual"}

# Threshold: if the number of medium-or-above matches reaches this count and
# no high-severity rule has already decided the verdict, the tweet is "edgy".
EDGY_MEDIUM_THRESHOLD = 2


# ---------------------------------------------------------------------------
# Pattern loading & compilation
# ---------------------------------------------------------------------------

def _load_whitelist() -> list[re.Pattern]:
    """Load and compile the false-positive whitelist patterns.

    The whitelist contains terms that look like profanity/slurs but are
    innocent (e.g. "Scunthorpe", "Niger", "therapist").  When a tweet
    matches a whitelist pattern, the corresponding pre-filter hit is
    suppressed to reduce false positives.

    Returns:
        list[re.Pattern]: Compiled regex patterns for whitelisted terms.
    """
    if not WHITELIST_PATH.exists():
        return []
    data = json.loads(WHITELIST_PATH.read_text(encoding="utf-8"))
    compiled = []
    for entry in data.get("terms", []):
        try:
            compiled.append(re.compile(entry["pattern"], re.IGNORECASE | re.UNICODE))
        except re.error:
            continue
    return compiled


def _normalize_text(text: str) -> str:
    """Normalize unicode in *text* to NFC form for consistent matching.

    Twitter content may arrive in various Unicode normalization forms.
    Converting to NFC ensures that composed and decomposed characters are
    treated identically by the regex engine.

    Args:
        text: Raw tweet text, possibly containing emoji or accented chars.

    Returns:
        str: NFC-normalized copy of the input.
    """
    return unicodedata.normalize("NFC", text)


def load_patterns(
    languages: list[str] | None = None,
    categories: list[str] | None = None,
    min_severity: str = "low",
) -> list[dict]:
    """Load and compile regex patterns from JSON files in ``patterns/``.

    Each returned dict has the compiled ``re.Pattern`` object plus metadata
    so that match results can be traced back to their source language,
    category, severity, and human-readable description.

    Args:
        languages: ISO 639-1 codes to load (e.g. ``["en", "es"]``).
            ``None`` or ``["all"]`` loads every file found in the directory.
        categories: Category names to include.  ``None`` loads all.
        min_severity: Minimum severity to include (``"low"``, ``"medium"``,
            or ``"high"``).  Patterns below this level are skipped.

    Returns:
        list[dict]: Compiled pattern entries.  Each entry contains:
            - ``regex`` (``re.Pattern``): the compiled pattern
            - ``language`` (str): language name (e.g. ``"English"``)
            - ``code`` (str): ISO 639-1 code
            - ``category`` (str): e.g. ``"profanity"``
            - ``severity`` (str): ``"low"`` / ``"medium"`` / ``"high"``
            - ``description`` (str): human-readable note

    Raises:
        FileNotFoundError: If the ``patterns/`` directory does not exist.
    """
    if not PATTERNS_DIR.is_dir():
        raise FileNotFoundError(
            f"Patterns directory not found: {PATTERNS_DIR}\n"
            "Create it and add at least one language file (e.g. en.json)."
        )

    # Determine the minimum severity index for filtering.
    min_sev_idx = SEVERITY_LEVELS.index(min_severity) if min_severity in SEVERITY_LEVELS else 0

    # Decide which language files to load.
    load_all = languages is None or languages == ["all"]
    pattern_files: list[Path] = []
    if load_all:
        pattern_files = sorted(PATTERNS_DIR.glob("*.json"))
    else:
        for code in languages:
            fp = PATTERNS_DIR / f"{code}.json"
            if fp.exists():
                pattern_files.append(fp)

    compiled: list[dict] = []

    for fp in pattern_files:
        data = json.loads(fp.read_text(encoding="utf-8"))

        # Skip metadata files or files without the expected structure
        # (e.g. _meta.json which has "categories" as a list, not a dict).
        cats = data.get("categories", {})
        if not isinstance(cats, dict):
            continue

        lang_name = data.get("language", fp.stem)
        lang_code = data.get("code", fp.stem)

        for cat_name, cat_data in cats.items():
            # Skip categories the caller does not care about.
            if categories and cat_name not in categories:
                continue

            for entry in cat_data.get("patterns", []):
                severity = entry.get("severity", "low")

                # Skip patterns below the requested severity floor.
                sev_idx = SEVERITY_LEVELS.index(severity) if severity in SEVERITY_LEVELS else 0
                if sev_idx < min_sev_idx:
                    continue

                try:
                    # Compile once with IGNORECASE and UNICODE for
                    # consistent cross-language matching.
                    regex = re.compile(entry["pattern"], re.IGNORECASE | re.UNICODE)
                except re.error:
                    # Skip malformed regexes rather than crashing the
                    # whole pipeline -- log a warning at the console.
                    continue

                compiled.append({
                    "regex": regex,
                    "language": lang_name,
                    "code": lang_code,
                    "category": cat_name,
                    "severity": severity,
                    "description": entry.get("description", ""),
                })

    return compiled


# ---------------------------------------------------------------------------
# Tweet scanning
# ---------------------------------------------------------------------------

def scan_tweet(text: str, patterns: list[dict], whitelist: list[re.Pattern] | None = None) -> dict:
    """Run all compiled patterns against a single tweet's text.

    Args:
        text: The full tweet text (will be NFC-normalized internally).
        patterns: Pre-compiled pattern list from :func:`load_patterns`.
        whitelist: Optional list of compiled whitelist patterns.  When
            a pattern match overlaps with a whitelisted term, the match
            is suppressed to avoid false positives (Scunthorpe problem).

    Returns:
        dict: A result dict containing:
            - ``matches`` (list[dict]): every individual match with its
              category, severity, language, description, and the matched
              substring.
            - ``verdict`` (str): one of ``"hateful"``, ``"inappropriate"``,
              ``"edgy"``, or ``"clean"``.
            - ``match_score`` (float): 0.0--1.0 composite severity score.
    """
    normalized = _normalize_text(text)
    whitelist = whitelist or []

    # Pre-compute all whitelist match spans so we can check overlap.
    wl_spans: list[tuple[int, int]] = []
    for wl in whitelist:
        for wl_match in wl.finditer(normalized):
            wl_spans.append((wl_match.start(), wl_match.end()))

    matches: list[dict] = []

    for pat in patterns:
        match = pat["regex"].search(normalized)
        if match:
            # Suppress if the match falls within a whitelisted span.
            m_start, m_end = match.start(), match.end()
            if any(ws <= m_start and we >= m_end for ws, we in wl_spans):
                continue

            matches.append({
                "matched_text": match.group(),
                "category": pat["category"],
                "severity": pat["severity"],
                "language": pat["language"],
                "code": pat["code"],
                "description": pat["description"],
            })

    # --- Compute verdict --------------------------------------------------
    verdict = "clean"

    if matches:
        has_high_hateful = any(
            m["severity"] == "high" and m["category"] in HATEFUL_CATEGORIES
            for m in matches
        )
        has_high_inappropriate = any(
            m["severity"] == "high" and m["category"] in INAPPROPRIATE_CATEGORIES
            for m in matches
        )
        medium_plus_count = sum(
            1 for m in matches
            if SEVERITY_LEVELS.index(m["severity"]) >= SEVERITY_LEVELS.index("medium")
        )

        if has_high_hateful:
            verdict = "hateful"
        elif has_high_inappropriate:
            verdict = "inappropriate"
        elif medium_plus_count >= EDGY_MEDIUM_THRESHOLD:
            verdict = "edgy"
        else:
            # Has matches but none meet the escalation thresholds.
            verdict = "edgy" if len(matches) >= EDGY_MEDIUM_THRESHOLD else "clean"

    # --- Compute match_score (0.0-1.0) ------------------------------------
    raw_score = sum(SEVERITY_WEIGHTS.get(m["severity"], 0.1) for m in matches)
    match_score = round(min(raw_score, MAX_SCORE), 4)

    return {
        "matches": matches,
        "verdict": verdict,
        "match_score": match_score,
    }


# ---------------------------------------------------------------------------
# Summary printing
# ---------------------------------------------------------------------------

def print_summary(results: list[dict], console: Console) -> None:
    """Print a rich summary table of pre-filter results.

    Shows breakdowns by category, language, severity, and verdict so the
    user can quickly gauge how the pattern set is performing.

    Args:
        results: The full list of annotated tweet dicts (each has a
            ``prefilter`` key added by :func:`main`).
        console: Rich Console instance used for output.
    """
    all_matches: list[dict] = []
    for r in results:
        all_matches.extend(r.get("prefilter", {}).get("matches", []))

    # Category breakdown
    cat_counts = Counter(m["category"] for m in all_matches)
    lang_counts = Counter(m["language"] for m in all_matches)
    sev_counts = Counter(m["severity"] for m in all_matches)
    verdict_counts = Counter(r.get("prefilter", {}).get("verdict", "clean") for r in results)

    console.print("\n[bold]Pre-filter summary[/]\n")

    # Verdicts
    table = Table(title="Verdicts")
    table.add_column("Verdict", style="cyan")
    table.add_column("Count", justify="right")
    for v in ("hateful", "inappropriate", "edgy", "clean"):
        table.add_row(v, str(verdict_counts.get(v, 0)))
    console.print(table)

    # Matches per category
    if cat_counts:
        table = Table(title="Matches by Category")
        table.add_column("Category", style="magenta")
        table.add_column("Count", justify="right")
        for cat, count in cat_counts.most_common():
            table.add_row(cat, str(count))
        console.print(table)

    # Matches per language
    if lang_counts:
        table = Table(title="Matches by Language")
        table.add_column("Language", style="green")
        table.add_column("Count", justify="right")
        for lang, count in lang_counts.most_common():
            table.add_row(lang, str(count))
        console.print(table)

    # Matches per severity
    if sev_counts:
        table = Table(title="Matches by Severity")
        table.add_column("Severity", style="yellow")
        table.add_column("Count", justify="right")
        for sev in SEVERITY_LEVELS:
            if sev in sev_counts:
                table.add_row(sev, str(sev_counts[sev]))
        console.print(table)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main():
    """CLI entry point: load patterns, scan tweets, write results."""
    config = load_config()
    prefilter_cfg = config.get("prefilter", {})

    # --- Argument parsing -------------------------------------------------
    parser = argparse.ArgumentParser(
        description="Regex/keyword pre-filter for tweet toxicity screening.",
    )
    parser.add_argument(
        "input",
        nargs="?",
        default="tweets_parsed.json",
        help="Path to the parsed tweets JSON file (default: tweets_parsed.json).",
    )
    parser.add_argument(
        "--languages",
        default=None,
        help=(
            "Comma-separated language codes to scan (e.g. en,es,fr). "
            "Default: all languages found in patterns/."
        ),
    )
    parser.add_argument(
        "--categories",
        default=None,
        help=(
            "Comma-separated categories to scan (e.g. profanity,slurs). "
            "Default: all categories."
        ),
    )
    parser.add_argument(
        "--min-severity",
        default=None,
        choices=list(SEVERITY_LEVELS),
        help="Minimum severity to include (default: low).",
    )
    parser.add_argument(
        "--output",
        default="prefilter_flagged.json",
        help="Output path for flagged-only results (default: prefilter_flagged.json).",
    )
    args = parser.parse_args()

    console = Console()

    # --- Merge CLI args with config defaults ------------------------------
    # CLI flags override config.json values; config.json overrides built-in
    # defaults.  This mirrors how analyze.py handles its settings.
    if args.languages is not None:
        lang_list = [l.strip() for l in args.languages.split(",")]
    else:
        lang_list = prefilter_cfg.get("languages", ["all"])

    if args.categories is not None:
        cat_list = [c.strip() for c in args.categories.split(",")]
    else:
        cat_list = prefilter_cfg.get("categories", None)

    min_severity = args.min_severity or prefilter_cfg.get("min_severity", "low")

    # --- Load & compile patterns once at startup --------------------------
    console.print("[bold]Loading patterns...[/]")
    try:
        patterns = load_patterns(
            languages=lang_list,
            categories=cat_list,
            min_severity=min_severity,
        )
    except FileNotFoundError as exc:
        console.print(f"[bold red]Error:[/] {exc}")
        raise SystemExit(1)

    console.print(
        f"  Compiled [cyan]{len(patterns)}[/] patterns "
        f"(languages={lang_list}, categories={cat_list or 'all'}, "
        f"min_severity={min_severity})"
    )

    if not patterns:
        console.print(
            "[yellow]Warning:[/] No patterns loaded. "
            "Check your patterns/ directory and filter settings."
        )

    # --- Load whitelist for false-positive suppression --------------------
    whitelist = _load_whitelist()
    if whitelist:
        console.print(f"  Loaded [cyan]{len(whitelist)}[/] whitelist patterns (false-positive suppression)")

    # --- Load tweets ------------------------------------------------------
    input_path = Path(args.input)
    if not input_path.exists():
        console.print(f"[bold red]Error:[/] Input file not found: {input_path}")
        raise SystemExit(1)

    tweets: list[dict] = json.loads(input_path.read_text(encoding="utf-8"))
    console.print(f"  Loaded [cyan]{len(tweets)}[/] tweets from {input_path}")

    # --- Scan every tweet with a progress bar -----------------------------
    results: list[dict] = []

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("Pre-filtering tweets...", total=len(tweets))

        for tweet in tweets:
            text = tweet.get("full_text", tweet.get("text", ""))
            scan = scan_tweet(text, patterns, whitelist=whitelist)
            # Attach pre-filter metadata to a copy of the original tweet.
            annotated = {**tweet, "prefilter": scan}
            results.append(annotated)
            progress.advance(task)

    # --- Write outputs ----------------------------------------------------
    # Full results (every tweet, regardless of matches).
    full_output = Path("prefilter_results.json")
    full_output.write_text(
        json.dumps(results, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    # Flagged-only (tweets with at least one match).
    flagged = [r for r in results if r["prefilter"]["matches"]]
    flagged_output = Path(args.output)
    flagged_output.write_text(
        json.dumps(flagged, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    console.print(
        f"\n[bold green]Done![/] "
        f"{len(flagged)} flagged, "
        f"{len(results) - len(flagged)} clean"
    )
    console.print(f"  All results    -> {full_output}")
    console.print(f"  Flagged tweets -> {flagged_output}")

    # --- Summary tables ---------------------------------------------------
    print_summary(results, console)


if __name__ == "__main__":
    main()

"""
Step 3: Interactive terminal review of flagged tweets.

Presents each flagged tweet in a rich panel and lets the user approve or
reject it for deletion.  Supports bulk auto-deletion of configured
high-severity categories to speed up review of large queues.

Outputs:

- ``delete_queue.json`` -- tweets confirmed for deletion.
- ``keep_list.json`` -- tweets explicitly kept.

Usage::

    python review.py [flagged_tweets.json]
"""
import json
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt

from settings import load_config

# Map category names to Rich markup colors for visual severity cues.
CATEGORY_COLORS = {
    "hateful": "bold red",
    "aggressive": "red",
    "inappropriate": "yellow",
    "edgy": "cyan",
}


def main():
    """Run the interactive review loop.

    Loads flagged tweets, sorts them by severity (worst first), and
    iterates through each one prompting the user for an action.  The
    ``a`` (auto) command bulk-processes all remaining tweets by
    auto-deleting those in the configured auto-delete categories and
    keeping the rest.
    """
    config = load_config()
    # Categories that should be deleted without asking when the user
    # presses "a" for auto-mode.
    auto_cats = set(config["analysis"]["auto_delete_categories"])

    src = sys.argv[1] if len(sys.argv) > 1 else "flagged_tweets.json"
    console = Console()
    flagged = json.loads(Path(src).read_text(encoding="utf-8"))

    if not flagged:
        console.print("[green]No flagged tweets to review!")
        return

    # Sort by severity so the most concerning tweets appear first, giving
    # the reviewer immediate visibility into the worst content.
    severity = {"hateful": 0, "aggressive": 1, "inappropriate": 2, "edgy": 3}
    flagged.sort(key=lambda t: severity.get(t.get("category", ""), 99))

    console.print(f"\n[bold]{len(flagged)} tweets to review[/]")
    console.print(f"Auto-delete categories (from config): {', '.join(auto_cats)}\n")
    console.print("Commands: [bold]y[/]=delete  [bold]n[/]=keep  [bold]s[/]=skip  [bold]a[/]=auto-delete configured categories  [bold]q[/]=quit\n")

    delete_queue = []
    keep_list = []

    # Use a while-loop with manual index advancement (instead of for-loop)
    # because the "a" (auto) command breaks out early after processing
    # all remaining tweets in bulk.
    i = 0
    while i < len(flagged):
        t = flagged[i]
        cat = t.get("category", "unknown")
        color = CATEGORY_COLORS.get(cat, "white")

        panel = Panel(
            t.get("full_text", ""),
            title=f"[{color}]{cat.upper()}[/] (confidence: {t.get('confidence', '?')})",
            subtitle=f"ID: {t.get('id', '?')} | {t.get('created_at', '')} | reply_to: {t.get('in_reply_to_screen_name', 'N/A')}",
            border_style=color,
        )
        console.print(f"\n[dim]({i+1}/{len(flagged)})[/]")
        console.print(panel)
        console.print(f"[dim]Reason: {t.get('reason', 'N/A')}[/]")

        choice = Prompt.ask("Action", choices=["y", "n", "s", "a", "q"], default="s")

        if choice == "y":
            delete_queue.append(t)
        elif choice == "n":
            keep_list.append(t)
        elif choice == "a":
            # Bulk-process everything from the current position onward:
            # auto-delete tweets matching configured categories, keep the rest.
            for tt in flagged[i:]:
                if tt.get("category") in auto_cats:
                    delete_queue.append(tt)
                else:
                    keep_list.append(tt)
            break
        elif choice == "q":
            break
        # "s" (skip) does nothing -- the tweet is neither queued nor kept.

        i += 1

    # Write compact summaries (truncated text) rather than full tweet objects
    # to keep the queue files small and human-readable.
    Path("delete_queue.json").write_text(
        json.dumps([{"id": t.get("id"), "text": t.get("full_text", "")[:100], "category": t.get("category", "unknown")} for t in delete_queue],
                   indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    Path("keep_list.json").write_text(
        json.dumps([{"id": t.get("id"), "text": t.get("full_text", "")[:100]} for t in keep_list],
                   indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    console.print(f"\n[bold green]{len(delete_queue)}[/] tweets queued for deletion -> delete_queue.json")
    console.print(f"[bold blue]{len(keep_list)}[/] tweets kept -> keep_list.json")


if __name__ == "__main__":
    main()

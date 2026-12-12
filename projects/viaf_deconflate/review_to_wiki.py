#!/usr/bin/env python3
"""review_to_wiki.py -- turn the viaf_deconflate review worklist
(``output/review.txt``) into wikitext: one sortable table per outcome, with QIDs
as {{Q|...}} and the deprecated VIAF value linked. Pure text -- pywikibot is
only imported for --save (publish to User:Difool/viaf_deconflation).

The state file is tab-separated: QID<TAB>viaf_dep<TAB>outcome<TAB>date<TAB>detail
(see record_state in deconflate.py). Any *.txt in that shape works, so you can
also point it at output/done.txt for an edit log.

Usage:
    python projects/viaf_deconflate/review_to_wiki.py            # -> stdout
    python projects/viaf_deconflate/review_to_wiki.py --out review.wiki
    python projects/viaf_deconflate/review_to_wiki.py output/done.txt
    python projects/viaf_deconflate/review_to_wiki.py --save --dry-run   # diff only
    python projects/viaf_deconflate/review_to_wiki.py --save             # publish
"""
import argparse
import ast
import re
from collections import OrderedDict
from pathlib import Path

DEFAULT_REVIEW = Path(__file__).resolve().parent / "output" / "review.txt"
DEFAULT_DONE = Path(__file__).resolve().parent / "output" / "done.txt"
DEFAULT_CHECKED = Path(__file__).resolve().parent / "output" / "checked.txt"
PAGE_TITLE = "User:Difool/viaf_deconflation"
# The clash lists in a detail: live_review=[(old, target, owners), ...] (newer
# rows) or live_review=['old', ...] (older rows, no owner recorded).
CLASH_RE = re.compile(r"\b(live_review|wrong)=(\[[^\]]*\])")

# Outcomes shown first (most attention needed); anything else follows, as-seen.
ORDER = [
    "NEW_CLUSTER_CONFLATED", "AMBIGUOUS_SHARED_ID", "DUPLICATE_RANK",
    "INCONSISTENT", "PROBABLY_CONFLATED", "CORRECT_AS_OF_NOW",
    "LIST_REDIRECT", "LIST_ABANDONED", "INSUFFICIENT",
]


TERMS = [
    "'''Terms used on this page'''",
    "* '''Old cluster:''' the VIAF cluster on the item that is deprecated as a "
    "conflation (the ''Deprecated VIAF'' column).",
    "* '''New cluster:''' a VIAF cluster found by looking up one of the item's "
    "authority ids (GND, LC, ISNI&hellip;) in VIAF now.",
]

# One-line explanation printed under each section heading.
DESCRIPTIONS = {
    "AMBIGUOUS_SHARED_ID":
        "The item's ids have moved out of the old cluster, but the cluster still "
        "holds an id that fits this item (a shared id, or an ISNI/FAST-type id). "
        "No other Wikidata item has the cluster as its own VIAF id, so it's "
        "unclear whether the conflation is really gone.",
    "DUPLICATE_RANK":
        "The same VIAF value is on the item twice: once at normal rank and once "
        "deprecated as a conflation. One of the two statements is wrong.",
    "INCONSISTENT":
        "The item's ids are split over more than one large new cluster, or a "
        "normal-rank VIAF on the item disagrees. The item may mix two people, or "
        "VIAF may simply not have merged one person's clusters. The bot won't "
        "choose between them.",
    "PROBABLY_CONFLATED":
        "The old cluster still holds an id that isn't on this item and isn't "
        "linked to any other item. It may belong to another person, so the "
        "conflation is unclear.",
    "CORRECT_AS_OF_NOW":
        "VIAF has fixed the old cluster, and the bot has made it normal rank "
        "again. It's listed because some of the item's ids also turn up in "
        "another new cluster, so check that the item isn't two people.",
    "LIST_REDIRECT":
        "The old cluster now redirects to another cluster. Check whether the "
        "target is the right VIAF for this item.",
    "INSUFFICIENT":
        "The item has no authority ids the bot could check against VIAF, so "
        "there isn't enough evidence to decide.",
    "REDIRECT_REVIEW":
        "A normal-rank VIAF on the item now redirects, but the redirect target "
        "is already on another item. Possibly a duplicate item or a conflation. "
        "The ''Other item'' column shows the redirect and the item that has the "
        "target (empty for rows checked before this was recorded).",
    "REDIRECT_FIX":
        "The bot deprecated a normal-rank VIAF that now redirects or was "
        "withdrawn. The item still has another VIAF that couldn't be confirmed "
        "and needs checking.",
    "RELABEL_ONLY":
        "The old cluster no longer holds this person; the new cluster is already "
        "on the item. The bot changed the deprecation reason to \"refers to a "
        "different subject\". The item has another VIAF that couldn't be "
        "confirmed and needs checking.",
}


def parse(path: str) -> list[tuple[str, str, str, str, str]]:
    """Rows of (qid, viaf_dep, outcome, date, detail) from a state file."""
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3 or not parts[0].startswith("Q"):
                continue
            qid, dep, outcome = parts[0].strip(), parts[1].strip(), parts[2].strip()
            date = parts[3].strip() if len(parts) > 3 else ""
            detail = parts[4].strip() if len(parts) > 4 else ""
            rows.append((qid, dep, outcome, date, detail))
    return rows


def _cell(text: str) -> str:
    """Clean a detail for a wikitable cell: drop the ", needs a human" tail (the
    whole page is a review worklist), say "normal rank" rather than "live" /
    "not-deprecated", and guard the pipe."""
    return (text.replace(", needs a human", "")
                .replace("value is live", "value is normal rank")
                .replace("value is not-deprecated", "value is normal rank")
                .replace("live VIAF", "normal rank VIAF")
                .replace("|", "{{!}}").strip())


def _viaf(value: str) -> str:
    return f"[https://viaf.org/viaf/{value}/ {value}]" if value else ""


def latest_open(rows, done_path: Path | None, checked_path: Path | None = None):
    """Keep the last line per (qid, viaf_dep) -- a re-check appends a fresh one --
    and drop keys the bot has since settled (a done.txt line of the same key
    dated AFTER the review line; a same-day pair is an edit that still needs a
    human, which record_state writes to both files)."""
    last: "OrderedDict[tuple[str, str], tuple]" = OrderedDict()
    for r in rows:
        last.pop((r[0], r[1]), None)
        last[(r[0], r[1])] = r
    if done_path and done_path.exists():
        # The latest done.txt line per key; when it is newer than the review line
        # it is the current state: a plain edit settles the row (drop it), an edit
        # whose outcome still needs a human replaces the stale review line.
        done: dict[tuple[str, str], tuple] = {}
        # checked.txt (scanned, nothing to do) settles a row the same way.
        lines = parse(str(done_path))
        if checked_path and checked_path.exists():
            lines += parse(str(checked_path))
        for d in lines:
            k = (d[0], d[1])
            if k not in done or d[3] >= done[k][3]:
                done[k] = d
        kept: "OrderedDict[tuple[str, str], tuple]" = OrderedDict()
        for k, r in last.items():
            d = done.get(k)
            if d is None or d[3] <= r[3]:
                kept[k] = r
            elif _needs_human(d):
                kept[k] = d
        last = kept
    return list(last.values())


def _needs_human(row) -> bool:
    """Whether a state line still needs a human (a review outcome or a clash)."""
    return (row[2] in ORDER or row[2] == "REDIRECT_REVIEW"
            or "live_review=" in row[4] or "rival_review=" in row[4])


def _other_items(detail: str) -> str:
    """'old → target, on {{Q|owner}}' for each clash recorded in the detail."""
    out = []
    for _kind, lst in CLASH_RE.findall(detail):
        try:
            entries = ast.literal_eval(lst)
        except (ValueError, SyntaxError):
            continue
        for e in entries:
            if not isinstance(e, tuple) or len(e) < 3:
                continue  # older row: no owner recorded
            old, target, owners = (str(x) for x in e[:3])
            qids = re.findall(r"Q\d+", owners)
            where = ", ".join(f"{{{{Q|{q}}}}}" for q in qids)
            if "deprecated here" in owners:
                where = "this item (deprecated)"
            out.append(f"{old} &rarr; {_viaf(target)}" + (f", on {where}" if where else ""))
    return "<br>".join(out)


def _short_detail(detail: str) -> str:
    """The detail without the clash lists (they move to the Other item column)."""
    return CLASH_RE.sub("", detail).strip()


def to_wiki(rows: list[tuple[str, str, str, str, str]]) -> str:
    groups: "OrderedDict[str, list]" = OrderedDict()
    for r in rows:
        groups.setdefault(r[2], []).append(r)
    keys = [o for o in ORDER if o in groups] + [o for o in groups if o not in ORDER]

    out = [f"Review worklist &mdash; {len(rows)} item(s), "
           f"generated from <code>output/review.txt</code>.", "", *TERMS, ""]
    for outcome in keys:
        g = sorted(groups[outcome], key=lambda r: int(r[0][1:]))
        out.append(f"== {outcome} ({len(g)}) ==")
        if outcome in DESCRIPTIONS:
            out.append(DESCRIPTIONS[outcome])
            out.append("")
        heads = ["#", "Item", "Deprecated VIAF", "Details", "Other item", "Date"]
        cells = [[str(i), f"{{{{Q|{qid}}}}}", _viaf(dep), _cell(_short_detail(detail)),
                  _other_items(detail), date]
                 for i, (qid, dep, _o, date, detail) in enumerate(g, 1)]
        # Leave out a column that is empty in every row of this table.
        keep = [c for c in range(len(heads))
                if c < 2 or any(row[c] for row in cells)]
        out.append('{| class="wikitable sortable"')
        out.append("! " + " !! ".join(heads[c] for c in keep))
        for row in cells:
            out.append("|-")
            out.append("| " + " || ".join(row[c] for c in keep))
        out.append("|}")
        out.append("")
    return "\n".join(out)


ROW_RE = re.compile(
    r"^\| \d+ \|\| \{\{Q\|(Q\d+)\}\} \|\| (?:\[https://viaf\.org/viaf/([^/\s]+)/)?",
    re.MULTILINE)


def row_keys(wiki: str) -> set[tuple[str, str]]:
    """(qid, deprecated viaf) of every table row in a generated page."""
    return {(q, dep or "") for q, dep in ROW_RE.findall(wiki)}


def change_summary(old: str, new: str) -> str:
    """Edit summary with the row counts, e.g. '193 items (+3 new, -27 resolved)'."""
    o, n = row_keys(old), row_keys(new)
    added, gone = len(n - o), len(o - n)
    parts = [f"+{added} new"] if added else []
    if gone:
        parts.append(f"-{gone} resolved")
    tail = f" ({', '.join(parts)})" if parts else " (details changed)"
    return f"update review worklist: {len(n)} items{tail}"


def save_page(wiki: str, dry_run: bool) -> None:
    """Save the page as DifoolBot when its text changed; --dry-run shows the diff.
    pywikibot's configured maxlag applies; a maxlag/HTTP failure raises, so the
    caller (sync_run.py) just skips the page update and the next run catches up."""
    import difflib

    import pywikibot as pwb

    from shared_lib.wikidata_site import ensure_login, get_site

    site = get_site()
    ensure_login()
    if site.user() != "DifoolBot":
        raise SystemExit(f"logged in as {site.user()!r}, not DifoolBot -- "
                         "run from D:\\python\\wikidata (user-config.py)")
    page = pwb.Page(site, PAGE_TITLE)
    old = page.text if page.exists() else ""
    if old.strip() == wiki.strip():
        print(f"{PAGE_TITLE}: unchanged, nothing to save.")
        return
    summary = change_summary(old, wiki)
    if dry_run:
        diff = list(difflib.unified_diff(old.splitlines(), wiki.splitlines(),
                                         "live", "new", n=0, lineterm=""))
        print("\n".join(diff[:200]))
        if len(diff) > 200:
            print(f"... ({len(diff) - 200} more diff lines)")
        print(f"\n[dry-run] would save {PAGE_TITLE}: {summary}")
        return
    page.text = wiki
    page.save(summary=summary, minor=False, bot=True)
    print(f"saved {PAGE_TITLE}: {summary}")


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("review", nargs="?", default=str(DEFAULT_REVIEW),
                    help="state file to read (default: output/review.txt)")
    ap.add_argument("--out", default=None, help="write wikitext here (else stdout)")
    ap.add_argument("--save", action="store_true",
                    help=f"save the page {PAGE_TITLE} as DifoolBot (only if changed)")
    ap.add_argument("--dry-run", action="store_true",
                    help="with --save: show the diff and summary, save nothing")
    args = ap.parse_args()

    if not Path(args.review).exists():
        print(f"no such file: {args.review}")
        return
    rows = parse(args.review)
    if Path(args.review).resolve() == DEFAULT_REVIEW.resolve():
        rows = latest_open(rows, DEFAULT_DONE, DEFAULT_CHECKED)
    wiki = to_wiki(rows)
    if args.save or args.dry_run:
        if Path(args.review).resolve() != DEFAULT_REVIEW.resolve():
            raise SystemExit("--save only publishes the default output/review.txt")
        save_page(wiki, args.dry_run)
        return
    if args.out:
        Path(args.out).write_text(wiki, encoding="utf-8")
        print(f"wrote {len(rows)} row(s) to {args.out}")
    else:
        print(wiki)


if __name__ == "__main__":
    main()

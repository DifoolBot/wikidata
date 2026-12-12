#!/usr/bin/env python3
"""redirect_review_dryrun.py -- READ-ONLY dry run of a proposed rule for the
REDIRECT_REVIEW rows in output/review.txt.

A REDIRECT_REVIEW row is an item whose normal-rank VIAF (``live``) now redirects
to a cluster (``target``) that is already on another Wikidata item (``owner``).
The proposed rule looks at the target cluster itself:

  WRONG_ON_ITEM  the target holds none of this item's authority ids -> the live
                 VIAF was never this person's; would deprecate it on the item
                 with P2241 = refers to a different subject (Q35773207).
  CONFLATED      the target also holds one of this item's ids -> VIAF mixes the
                 two people; stays on the review list (human decides).
  NOW_OK         the live value no longer redirects (VIAF changed again).
  WITHDRAWN      the live value is now abandoned / not found.
  NO_OWNER       the target is no longer on another item.
  ERROR          could not evaluate.

Nothing is written to Wikidata or to the state files. Two VIAF calls per live
value (the live value + the target cluster); stops on the same budget limits as
deconflate.py. Output: a TSV (one line per live value) and a summary.

Usage (from the repo root, PYTHONPATH=projects):
    python projects/viaf_deconflate/redirect_review_dryrun.py --out dry.tsv
    python projects/viaf_deconflate/redirect_review_dryrun.py --only Q606014,Q104443
"""
import argparse
import ast
import re
from collections import Counter
from pathlib import Path

import pywikibot as pwb

import shared_lib.constants as wd
from shared_lib.wikidata_site import ensure_login, get_repo
from viaf.authority_sources import AuthoritySources
from viaf.viaf_api_client import ViafApiClient, ViafRateLimitExceeded, ViafStatus
from viaf.wdqs_client import WdqsQueryError, query_wdqs
from viaf_deconflate.deconflate import (
    WKP, BudgetedViaf, BudgetExceeded, _item_has_matching_id, _redirect_target,
    collect_auth_ids,
)

REVIEW = Path(__file__).resolve().parent / "output" / "review.txt"
LIVE_RE = re.compile(r"live_review=(\[[^\]]*\])")


def redirect_review_rows(path: Path, only: set[str] | None) -> list[tuple[str, list[str]]]:
    rows: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        qid = parts[0].strip()
        # --only takes any row with a live_review value; else just REDIRECT_REVIEW.
        if only:
            if qid not in only:
                continue
        elif parts[2] != "REDIRECT_REVIEW":
            continue
        m = LIVE_RE.search(parts[4])
        values = [str(v) for v in ast.literal_eval(m.group(1))] if m else []
        rows.setdefault(qid, [])
        rows[qid] += [v for v in values if v not in rows[qid]]
    return sorted(rows.items(), key=lambda kv: int(kv[0][1:]))


def owners_of(viaf_id: str, exclude: str) -> list[tuple[str, str]]:
    """(QID, rank) of every other item holding this VIAF, any rank."""
    q = ('SELECT DISTINCT ?item ?rank WHERE { ?item p:P214 ?s. '
         f'?s ps:P214 "{viaf_id}"; wikibase:rank ?rank. }} LIMIT 20')
    out = []
    for row in query_wdqs(q):
        qid = row["item"]["value"].rsplit("/", 1)[-1]
        rank = row["rank"]["value"].rsplit("#", 1)[-1].replace("Rank", "").lower()
        if qid != exclude:
            out.append((qid, rank))
    return sorted(set(out))


def label(qid: str) -> str:
    it = pwb.ItemPage(get_repo(), qid)
    it.get()
    return it.labels.get("en") or it.labels.get("mul") or next(iter(it.labels.values()), "")


def matching_ids(qid: str, cluster, auth_ids) -> list[str]:
    """This item's authority ids that the cluster holds, as 'CODE:nsid'."""
    hits = []
    for code, records in cluster.source_mapping.items():
        if code == WKP:
            continue
        for nsid, content_id in records:
            if _item_has_matching_id(qid, code, nsid, content_id, auth_ids):
                hits.append(f"{code}:{nsid}")
    return hits


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="comma-separated QIDs (default: all REDIRECT_REVIEW rows)")
    ap.add_argument("--out", help="write the TSV here (else stdout)")
    ap.add_argument("--max-viaf-calls", type=int, default=250)
    ap.add_argument("--min-day-remaining", type=int, default=100)
    args = ap.parse_args()

    only = {q.strip().upper() for q in args.only.split(",")} if args.only else None
    rows = redirect_review_rows(REVIEW, only)
    print(f"{len(rows)} REDIRECT_REVIEW item(s), "
          f"{sum(len(v) for _, v in rows)} live value(s)")

    ensure_login()
    sources = AuthoritySources()
    viaf = BudgetedViaf(ViafApiClient(), args.max_viaf_calls, args.min_day_remaining)
    header = ["qid", "label", "live", "target", "owners", "verdict", "item_ids_in_target", "note"]
    lines = ["\t".join(header)]
    counts: Counter = Counter()
    stopped = None

    for qid, lives in rows:
        try:
            item = pwb.ItemPage(get_repo(), qid)
            item.get()
            name = item.labels.get("en") or item.labels.get("mul") or ""
            auth_ids = collect_auth_ids(item, sources, set())  # incl. ISNI/FAST for matching
            live_now = {str(c.getTarget()) for c in item.claims.get(wd.PID_VIAF_ID, [])
                        if c.getRank() != "deprecated" and c.getSnakType() == "value"}
        except Exception as exc:  # noqa: BLE001
            lines.append("\t".join([qid, "", "", "", "", "ERROR", "", f"{type(exc).__name__}: {exc}"]))
            counts["ERROR"] += 1
            continue
        for live in lives:
            target, owners_txt, hits, note = "", "", "", ""
            try:
                if live not in live_now:
                    verdict, note = "GONE", "no longer a normal-rank VIAF on the item"
                else:
                    st = viaf.cluster(live)
                    if st.status == ViafStatus.REDIRECT:
                        target = _redirect_target(st)
                        owners = owners_of(target, qid) if target else []
                        owners_txt = ", ".join(f"{o} ({label(o)}, {r})" for o, r in owners)
                        tgt = viaf.cluster(target)
                        if tgt.status != ViafStatus.FOUND:
                            verdict, note = "ERROR", f"target status {tgt.status}"
                        else:
                            found = matching_ids(qid, tgt, auth_ids)
                            hits = ", ".join(found)
                            wkp = [n for n, _ in tgt.source_mapping.get(WKP, []) if n]
                            if wkp:
                                note = "target WKP=" + ",".join(wkp)
                            if not owners:
                                verdict = "NO_OWNER"
                            elif found:
                                verdict = "CONFLATED"
                            else:
                                verdict = "WRONG_ON_ITEM"
                    elif st.status in (ViafStatus.ABANDONED, ViafStatus.NOT_FOUND, ViafStatus.EMPTY):
                        verdict = "WITHDRAWN"
                    else:
                        verdict = "NOW_OK"
            except (BudgetExceeded, ViafRateLimitExceeded) as exc:
                stopped = str(exc)
                break
            except (WdqsQueryError, Exception) as exc:  # noqa: BLE001
                verdict, note = "ERROR", f"{type(exc).__name__}: {exc}"
            counts[verdict] += 1
            lines.append("\t".join([qid, name, live, target, owners_txt, verdict, hits, note]))
            print(f"{qid} {live} -> {target or '-'}: {verdict} {hits}")
        if stopped:
            break

    text = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(text)
    print("summary:", dict(counts), f"viaf calls={viaf.calls}")
    if stopped:
        print("STOPPED:", stopped)


if __name__ == "__main__":
    main()

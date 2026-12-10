"""Dry-run check of the VIAF lookup for skipped authority sources.

Takes a small sample of humans that carry both the source id (e.g. ISNI P213,
CONOR.SI P1280) and a VIAF ID (P214), runs the same lookup + checks the bot's
process_record does, and compares the cluster VIAF returns with the item's
existing P214. Writes nothing to Wikidata or the report DB.

Run from D:\\python\\wikidata\\projects:
    python -m viaf.check_source_lookup            # P213 + P1280, 10 each
    python -m viaf.check_source_lookup P213 --n 5
    python -m viaf.check_source_lookup --dry       # sample only, no VIAF calls

Each item costs one VIAF API call (daily quota ~1000).
"""

import argparse
import random
import time
from datetime import datetime, timezone

import requests

from viaf.authority_sources import AuthorityRecord, AuthoritySources
from viaf.paths import DATA_DIR
from viaf.viaf_api_client import ViafApiClient, ViafRateLimitExceeded, ViafStatus

ENDPOINT = "https://query-next.wikidata.org/sparql"
HEADERS = {
    "Accept": "application/sparql-results+json",
    "User-Agent": "DifoolBot (https://www.wikidata.org/wiki/User:DifoolBot)",
}
WKP = "WKP"
VIAF_PAUSE_SECS = 3

QUERY = """
PREFIX wikibase: <http://wikiba.se/ontology#>
PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX p: <http://www.wikidata.org/prop/>
PREFIX ps: <http://www.wikidata.org/prop/statement/>
SELECT ?item (SAMPLE(?id) AS ?local) (SAMPLE(?viaf) AS ?v)
       (COUNT(DISTINCT ?id) AS ?nid) (COUNT(DISTINCT ?viaf) AS ?nviaf) WHERE {
  ?item wdt:P31 wd:Q5 ; wdt:{pid} ?id ; wdt:P214 ?viaf .
}
GROUP BY ?item
LIMIT 3000
"""


def sample_items(pid: str, n: int, seed: int) -> list[tuple[str, str, str]]:
    """(qid, local id, viaf) for n items with exactly one truthy id and one P214."""
    r = requests.get(
        ENDPOINT, params={"query": QUERY.replace("{pid}", pid)}, headers=HEADERS, timeout=120
    )
    r.raise_for_status()
    rows = []
    for b in r.json()["results"]["bindings"]:
        if b["nid"]["value"] != "1" or b["nviaf"]["value"] != "1":
            continue
        rows.append(
            (b["item"]["value"].rsplit("/", 1)[-1], b["local"]["value"], b["v"]["value"])
        )
    random.Random(seed).shuffle(rows)
    return rows[:n]


def check(src, client: ViafApiClient, qid: str, local: str, wd_viaf: str) -> dict:
    """Mirror of ViafBot.process_record up to (not including) the edit."""
    rec = AuthorityRecord(qid, local)
    src.compute_viaf_search_key(rec)
    out = {"qid": qid, "local": local, "key": rec.viaf_search_key, "wd_viaf": wd_viaf}
    lookup = client.query_viaf_sourceid(src.viaf_code, rec.viaf_search_key)
    out["status"] = lookup.status
    if lookup.status == ViafStatus.REDIRECT:
        out["found_viaf"] = f"redirect->{lookup.redirect_to}"
    if lookup.status != ViafStatus.FOUND:
        out["verdict"] = f"no cluster ({lookup.status})"
        return out
    out["found_viaf"] = lookup.viaf_cluster_id
    nsids = lookup.source_mapping.get(src.viaf_code, [])
    has_local = any(src.matches_viaf_external_id(ns, c, rec) for ns, c in nsids)
    locals_ = sorted({src.canonical_local_auth_id(ns) for ns, _ in nsids})
    wkps = sorted({q for q, _ in lookup.source_mapping.get(WKP, [])})
    out["cluster_ids"] = ",".join(locals_)
    out["wkp"] = ",".join(wkps)
    out["sources"] = ",".join(sorted(lookup.source_mapping))

    # what the bot would have decided (it never sees these items: they have P214)
    if len(locals_) == 0:
        bot = "skip: no local_auth_ids"
    elif len(locals_) > 1:
        bot = "skip: multiple local_auth_ids"
    elif not has_local:
        bot = "skip: local_auth_id not found"
    elif [q for q in wkps if q != qid]:
        bot = "skip: WKP on other item"
    else:
        bot = "would add"
    out["bot"] = bot
    out["verdict"] = "MATCH" if lookup.viaf_cluster_id == wd_viaf else "DIFFERENT"
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("pids", nargs="*", default=["P213", "P1280"])
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--seed", type=int, default=20261210)
    ap.add_argument("--dry", action="store_true", help="sample only, no VIAF calls")
    args = ap.parse_args()

    sources = AuthoritySources()
    client = ViafApiClient()
    now = datetime.now(timezone.utc)
    out_file = DATA_DIR / f"check_source_lookup_{now:%Y-%m-%d_%H%M}.md"
    lines = [f"# VIAF lookup check {now:%Y-%m-%d %H:%M} UTC", ""]

    stop = False
    for pid in args.pids:
        src = sources.get(pid)
        items = sample_items(pid, args.n, args.seed)
        lines += [f"## {pid} {src.description} (VIAF code {src.viaf_code})", ""]
        lines += ["| item | id | search key | P214 | VIAF found | verdict | bot would | cluster ids | WKP | sources |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        tally: dict[str, int] = {}
        for qid, local, wd_viaf in items:
            if args.dry:
                rec = AuthorityRecord(qid, local)
                src.compute_viaf_search_key(rec)
                lines.append(f"| {qid} | {local} | {rec.viaf_search_key} | {wd_viaf} | | dry | | | | |")
                continue
            try:
                r = check(src, client, qid, local, wd_viaf)
            except ViafRateLimitExceeded:
                lines.append("| | | | | | **VIAF rate limit hit, stopped** | | | | |")
                stop = True
                break
            except Exception as e:  # keep going; record the failure
                r = {"qid": qid, "local": local, "wd_viaf": wd_viaf, "verdict": f"ERROR {type(e).__name__}: {e}"}
            tally[r["verdict"]] = tally.get(r["verdict"], 0) + 1
            lines.append(
                "| {qid} | {local} | {key} | {wd_viaf} | {found} | {verdict} | {bot} | {cids} | {wkp} | {srcs} |".format(
                    qid=qid, local=local, key=r.get("key", ""), wd_viaf=wd_viaf,
                    found=r.get("found_viaf", ""), verdict=r["verdict"], bot=r.get("bot", ""),
                    cids=r.get("cluster_ids", ""), wkp=r.get("wkp", ""), srcs=r.get("sources", ""),
                )
            )
            print(lines[-1], flush=True)
            time.sleep(VIAF_PAUSE_SECS)
        lines += ["", "Tally: " + ", ".join(f"{k}: {v}" for k, v in sorted(tally.items())), ""]
        if stop:
            break

    out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {out_file}")


if __name__ == "__main__":
    main()

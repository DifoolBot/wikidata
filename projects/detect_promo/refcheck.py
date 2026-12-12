#!/usr/bin/env python3
"""Reference-independence check for fresh promo items.

A fresh vanity item often *looks* sourced: most references point back at the
subject itself. This classifies every reference on an item and counts what is
left once the non-independent ones are stripped:

  own       -- the official website (P856) of ANY item in the creator's cluster
               (person <-> company <-> book <-> founder), or a domain carrying
               the subject's / creator's name
  blocklist -- a rule on User:Difool/URL-deprecation-blocklist (read live, so the
               user's edits apply at once; cached in data/ as a fallback)
  suspect   -- paid-feature / PR-network domains seen in the sample but not (yet)
               on the blocklist; candidates for it, never added by this tool
  social, selfpub, directory, registry, wikimedia -- by host
  stated_in_own / stated_in_other -- P248 to a cluster item / to anything else
  independent -- everything else: the candidates a human still has to judge

The key number is `indep_domains`: distinct registrable domains in the
`independent` class. 0 with references present = "referenced, but only by
itself" -- the RfD worklist (sample of 100, 2026-12-12: 49 items had 0).

Used by collect_new_items.score_new_accounts (no extra API calls: the cluster's
entities are already fetched; one call per run for the blocklist page). Run on
its own to back-check an older day file (re-fetches the shortlist + clusters):

    python -m detect_promo.refcheck --day data/2026-12-10.json [--min-score 7]

READ-ONLY: never edits Wikidata or the blocklist page.
"""

import argparse
import io
import json
import os
import re
import sys
from collections import Counter
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
BLOCKLIST_PAGE = "User:Difool/URL-deprecation-blocklist"
BLOCKLIST_CACHE = os.path.join(DATA_DIR, "blocklist_cache.json")

SOCIAL = (
    "linkedin.com", "facebook.com", "fb.com", "instagram.com", "x.com", "twitter.com",
    "youtube.com", "youtu.be", "tiktok.com", "github.com", "gitlab.com", "pinterest.",
    "threads.net", "bsky.app", "t.me", "soundcloud.com", "spotify.com",
    "music.apple.com", "podcasts.apple.com", "vimeo.com", "reddit.com", "behance.net",
    "dribbble.com", "snapchat.com", "discord.", "twitch.tv", "linktr.ee", "beacons.ai",
    "patreon.com", "quora.com",
)
SELFPUB = (
    "wordpress.com", "blogspot.", "substack.com", "wixsite.com", "github.io",
    "medium.com", "notion.site", "webflow.io", "carrd.co", "weebly.com", "tumblr.com",
    "netlify.app", "vercel.app", "zenodo.org", "academia.edu", "researchgate.net",
    "ssrn.com", "figshare.com", "osf.io", "amazon.", "goodreads.com", "gumroad.com",
    "producthunt.com", "crunchbase.com", "pitchbook.com", "zoominfo.com", "apollo.io",
    "glassdoor.", "indeed.", "imdb.com", "discogs.com", "bandcamp.com",
    "play.google.com", "apps.apple.com", "chromewebstore.google.com", "orcid.org",
    "scholar.google", "gravatar.com", "patents.google.com", "openlibrary.org",
    "sourceforge.net", "pub.dev", "npmjs.com", "pypi.org", "musicbrainz.org",
    "shazam.com", "deezer.com", "last.fm", "genius.com", "songkick.com", "bandsintown.com",
)
DIRECTORY_RE = re.compile(
    r"northdata|cvrapi|bbb\.org|businessportal|infogreffe|cnpj|yellowpages|gleif|"
    r"rubypayeur|hidubai|societe\.com|pappers|kompany|dnb\.com|bizapedia|opengovus|"
    r"zaubacorp|tofler|allabolag|proff\.|firmenwissen|moneyhouse|empresite|infobel|"
    r"cylex|yelp\.|tripadvisor|google\.[a-z.]+/maps|maps\.google|maps\.apple|"
    r"openstreetmap|listafirme|aiqicha|qcc\.com|tianyancha|partnerdirectory|"
    r"compararsoftware|quemfornece|gulftalent|business-village|g2\.com|capterra|"
    r"trustpilot|clutch\.co|goodfirms|sortlist|f6s|startupblink|dealroom|tracxn"
)
REGISTRY_RE = re.compile(
    r"\.gov(\.|$)|\.gouv\.|\.gob\.|\.govt\.|registry|register|bolagsverket|"
    r"companieshouse|find-and-update\.company-information|handelsregister|kvk\.nl|"
    r"opencorporates|virk\.dk|ytj\.fi|brreg\.no|swissreg|euipo|wipo\.int|uspto|tmdn\.org|\.edu(\.|$)|\.ac\.[a-z]{2}$"
)
# Seen in the 2026-12-12 sample, not on the blocklist (yet): flagged as "suspect"
# so they do not count as independent. Proposed to the user as blocklist rows;
# move a pattern out of here once it is on the page.
SUSPECT_RE = re.compile(
    r"([a-z-]+\.)?einnews\.com/pr_news/|news\.featured\.com|"
    r"voyage[a-z]+\.com/interview/|humansoffuzia\.com/interview/|economicinsider\.com|"
    r"usbusinessnews\.com|hindustanmetro\.com|bizpreneurme\.com|"
    r"finance\.yahoo\.com/.*(press-release|prnewswire|globenewswire|accesswire)|"
    r"canvasrebel\.com|shoutout[a-z]+\.com|bostonvoyager\.com|digitaljournal\.com/pr/|"
    r"apnews\.com/press-release|benzinga\.com/pressreleases|marketwatch\.com/press-release"
)
URL_PROPS = ("P854", "P1065", "P973")
INDEPENDENT = "independent"


# ---------------------------------------------------------------- blocklist

def parse_blocklist(wikitext: str) -> list[dict]:
    """Table rows -> [{sec, pat, type}], `type` prefix|regex (see the page's how-to)."""
    rules, sec = [], None
    for line in wikitext.split("\n"):
        m = re.match(r"===\s*(.*?)\s*===", line)
        if m:
            sec = m.group(1)
            continue
        if line.startswith("| ") and "||" in line:
            cells = [c.strip() for c in line[1:].split("||")]
            if len(cells) >= 2 and cells[1] in ("prefix", "regex"):
                rules.append({"sec": sec, "pat": cells[0], "type": cells[1]})
    return rules


def load_blocklist(api_get=None) -> list[dict]:
    """Live rules from the user page (one API call), else the last cached copy."""
    if api_get is not None:
        try:
            data = api_get({
                "action": "query", "prop": "revisions", "titles": BLOCKLIST_PAGE,
                "rvprop": "content", "rvslots": "main",
            })
            page = data["query"]["pages"][0]
            text = page["revisions"][0]["slots"]["main"]["content"]
            rules = parse_blocklist(text)
            if rules:
                os.makedirs(DATA_DIR, exist_ok=True)
                with open(BLOCKLIST_CACHE, "w", encoding="utf-8") as fh:
                    json.dump(rules, fh, ensure_ascii=False, indent=0)
                return rules
        except Exception as exc:  # noqa: BLE001 -- a failed fetch must not kill the collector
            print(f"  (blocklist fetch failed: {exc}; using cache)", file=sys.stderr)
    try:
        return json.load(open(BLOCKLIST_CACHE, encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def _norm_url(u: str) -> str:
    return re.sub(r"^(https?://)?(www\.)?", "", u.strip().lower())


def blocklist_hit(url: str, rules: list[dict]) -> str | None:
    n = _norm_url(url)
    for r in rules:
        pat = r["pat"].lower()
        if r["type"] == "prefix" and n.startswith(pat):
            return r["sec"]
        if r["type"] == "regex":
            try:
                if re.match(r["pat"], n):
                    return r["sec"]
            except re.error:
                continue
    return None


# ---------------------------------------------------------------- domains

def _unarchive(u: str) -> str:
    return re.sub(r"^https?://(web\.)?archive\.org/web/\d+[a-z_]*\*?/", "", u.strip())


def host_of(u: str) -> str:
    u = _unarchive(u)
    p = urlparse(u if "://" in u else "http://" + u)
    h = (p.netloc or "").lower().split(":")[0]
    return re.sub(r"^(www\d?|m|mobile)\.", "", h)


def registrable(h: str) -> str:
    """Rough eTLD+1: example.co.uk, example.com.br, example.de."""
    parts = h.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac", "gov", "or", "ne", "edu"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _label(ent: dict) -> str:
    for lang in ("en", "mul"):
        v = (ent.get("labels") or {}).get(lang)
        if v:
            return v.get("value", "") if isinstance(v, dict) else str(v)
    labels = ent.get("labels") or {}
    if labels:
        v = next(iter(labels.values()))
        return v.get("value", "") if isinstance(v, dict) else str(v)
    return ""


def _mainvals(ent: dict, pid: str):
    for c in (ent.get("claims") or {}).get(pid, []):
        v = c.get("mainsnak", {}).get("datavalue", {}).get("value")
        if v is not None:
            yield v


def cluster_identity(cluster_ents: list[dict], creator: str) -> tuple[set, list]:
    """(own registrable domains from every cluster item's P856, name tokens)."""
    own = set()
    tokens = set(re.findall(r"[a-z0-9]{5,}", (creator or "").lower()))
    for e in cluster_ents:
        for u in _mainvals(e, "P856"):
            if isinstance(u, str) and u:
                own.add(registrable(host_of(u)))
        tokens |= set(re.findall(r"[a-z0-9]{5,}", _label(e).lower()))
    # generic words would make every news site "own"
    tokens -= {"official", "group", "media", "studio", "studios", "consulting", "global",
               "company", "limited", "digital", "solutions", "services", "international"}
    return own, sorted(tokens)


# ---------------------------------------------------------------- classify

def classify_url(url: str, own: set, tokens: list, rules: list[dict]) -> str:
    h = host_of(url)
    if not h:
        return "none"
    rd = registrable(h)
    full = _norm_url(_unarchive(url))
    if rd in own:
        return "own"
    if blocklist_hit(_unarchive(url), rules):
        return "blocklist"
    if SUSPECT_RE.search(full):
        return "suspect"
    if any(s in h for s in SOCIAL):
        return "social"
    if any(s in full for s in SELFPUB):
        return "selfpub"
    if h.endswith(("wikipedia.org", "wikidata.org", "wikimedia.org", "wikisource.org")):
        return "wikimedia"
    if DIRECTORY_RE.search(full):
        return "directory"
    if REGISTRY_RE.search(h):
        return "registry"
    first = rd.split(".")[0]
    # 'paris' must not make leparisien.fr "own": substring only for longer tokens
    if any(first == t or (len(t) >= 6 and t in first) for t in tokens):
        return "own"
    return INDEPENDENT


def refcheck(ent: dict, cluster_ents: list[dict], cluster_qids: set, creator: str,
             rules: list[dict]) -> dict:
    """Classify every reference on `ent`; see the module doc for the classes."""
    own, tokens = cluster_identity([ent, *cluster_ents], creator)
    counts: Counter = Counter()
    indep_domains: Counter = Counter()
    indep_props: Counter = Counter()
    for pid, claims in (ent.get("claims") or {}).items():
        for c in claims:
            for ref in c.get("references", []) or []:
                snaks = ref.get("snaks", {}) or {}
                urls = [
                    sn["datavalue"]["value"]
                    for p in URL_PROPS
                    for sn in snaks.get(p, [])
                    if isinstance(sn.get("datavalue", {}).get("value"), str)
                ]
                stated = [
                    sn["datavalue"]["value"].get("id")
                    for sn in snaks.get("P248", [])
                    if isinstance(sn.get("datavalue", {}).get("value"), dict)
                ]
                if urls:
                    k = classify_url(urls[0], own, tokens, rules)
                elif stated:
                    k = "stated_in_own" if stated[0] in cluster_qids else "stated_in_other"
                else:
                    k = "none"
                counts[k] += 1
                if k == INDEPENDENT:
                    indep_domains[registrable(host_of(urls[0]))] += 1
                    indep_props[pid] += 1
    total = sum(counts.values())
    return {
        "refs_total": total,
        "classes": dict(counts),
        "indep_refs": counts[INDEPENDENT],
        "indep_domains": len(indep_domains),
        "indep_domain_list": [d for d, _ in indep_domains.most_common(10)],
        "indep_props": [p for p, _ in indep_props.most_common(5)],
        "own_domains": sorted(own)[:10],
        "self_only": total > 0 and not indep_domains,
    }


# ---------------------------------------------------------------- back-check CLI

def backcheck(day_path: str, min_score: int) -> None:
    """Re-run the check on an older day file: re-fetches shortlist + cluster items."""
    import detect_promo.detect_promo_accounts as dp

    day = json.load(open(day_path, encoding="utf-8"))
    rows = [r for r in day.get("shortlist", []) if r.get("score", 0) >= min_score]
    by_user: dict[str, set] = {}
    for it in day.get("items", []):
        by_user.setdefault(it["user"], set()).add(it["qid"])
    qids = sorted({q for r in rows for q in by_user.get(r["user"], {r["qid"]})} | {r["qid"] for r in rows})
    print(f"{len(rows)} shortlist rows (score>={min_score}); fetching {len(qids)} items ...")
    ents = dp.get_entities(qids)
    rules = load_blocklist(dp.api_get)
    print(f"{len(rules)} blocklist rules")
    agg: Counter = Counter()
    n_self = n_ref = n_gone = 0
    for r in rows:
        ent = ents.get(r["qid"], {})
        if not ent or "missing" in ent:
            n_gone += 1
            continue
        cl = by_user.get(r["user"], {r["qid"]}) - {r["qid"]}
        res = refcheck(ent, [ents[q] for q in cl if q in ents and "missing" not in ents[q]],
                       cl | {r["qid"]}, r["user"], rules)
        agg.update(res["classes"])
        if res["refs_total"]:
            n_ref += 1
            n_self += res["self_only"]
        flag = "SELF-ONLY" if res["self_only"] else f"indep={res['indep_domains']}"
        print(f"  [{r['score']}] {r['qid']} {r['user'][:20]:<20} refs={res['refs_total']:<3} "
              f"{flag:<10} {' '.join(res['indep_domain_list'][:4])}")
    print(f"\n{n_gone} gone (deleted); of {n_ref} referenced items, {n_self} self-only")
    print("reference classes:", dict(agg.most_common()))


def main() -> None:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--day", required=True, help="a data/<date>.json day file")
    ap.add_argument("--min-score", type=int, default=7)
    args = ap.parse_args()
    backcheck(args.day, args.min_score)


if __name__ == "__main__":
    main()

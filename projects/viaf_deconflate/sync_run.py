"""One-command deconflate runner: git-sync + run + dated commit/push.

Removes the per-run bookkeeping (shard, PYTHONPATH, dated commit message, the
pull-before / commit-pull-push dance). The machine's shard is read ONCE from a
gitignored ``machine.conf`` next to this script, so you never retype it.

One-time setup on each machine (pick the half this machine owns):

    echo 1/2 > projects/viaf_deconflate/machine.conf     # local box
    echo 0/2 > projects/viaf_deconflate/machine.conf      # Toolforge

Daily use (on Toolforge the interpreter is ``python3``, not ``python``):

    python  projects/viaf_deconflate/sync_run.py --save          # local, real run
    python3 projects/viaf_deconflate/sync_run.py --save --job    # Toolforge (submit a job)

High replica lag? ``--drain`` classifies the full shard without saving (spends the
VIAF quota so it doesn't expire, settling the clean items) and lets reads through up to 300 s lag:

    python projects/viaf_deconflate/sync_run.py --drain            # lag too high to edit

Unattended (local only): ``--auto`` does nothing if this shard already had a
run/drain commit today; otherwise it SAVEs when no DifoolBot job is running on
Toolforge (asked over ssh) and the lag is <= 5 s (re-checked for 15 min), and
DRAINs otherwise:

    python projects/viaf_deconflate/sync_run.py --auto

After a save or a drain the review page User:Difool/viaf_deconflation is
regenerated and saved when it changed (``--no-page`` skips that), and the
shard's progress is printed (a banner once the shard is finished). A lock file
stops a second sync_run.py from starting while one is running.

Without --save/--drain/--auto it does a cheap capped preview (--max-items 10, no push).
Runs use the whole day's VIAF quota (``--min-day-remaining 0``, no reserve) unless
you override it. Extra args after the known flags pass straight through to
deconflate.py, e.g. ``--subset long`` or ``--min-day-remaining 100`` (restore the
reserve when the add-bot is active again). ``--dry-run`` prints every command;
``--no-git`` skips all git steps.
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
REPO_ROOT = PROJECT.parents[1]
CONF = PROJECT / "machine.conf"


def read_shard() -> str | None:
    """Shard 'I/M' from --shard is handled by the caller; here from env or conf."""
    env = os.environ.get("DECONFLATE_SHARD")
    if env:
        return env.strip()
    if CONF.exists():
        for line in CONF.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            return line.split("=", 1)[1].strip() if line.startswith("shard=") else line
    return None


def run(cmd: list[str], *, env: dict | None = None, dry: bool, check: bool = True,
        allow_fail: bool = False) -> int:
    """Run a command from the repo root, or just print it under --dry-run."""
    printable = " ".join(cmd)
    if dry:
        print(f"  [dry-run] {printable}")
        return 0
    print(f"  $ {printable}")
    rc = subprocess.run(cmd, cwd=REPO_ROOT, env=env).returncode
    if rc and check and not allow_fail:
        sys.exit(f"command failed (exit {rc}): {printable}")
    return rc


def git(*args: str, dry: bool, **kw) -> int:
    return run(["git", *args], dry=dry, **kw)


LOCK_FILE = PROJECT / ".sync_run.lock"


def acquire_lock():
    """Exclusive OS lock on LOCK_FILE, held until the process exits (the OS
    releases it on a crash too). Returns the open file, or None when another
    sync_run.py holds it -- two runs at once scramble the state and the stats."""
    fh = open(LOCK_FILE, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def has_staged_changes() -> bool:
    return subprocess.run(["git", "diff", "--cached", "--quiet"],
                          cwd=REPO_ROOT).returncode != 0


TOOLFORGE_SSH = "difool@login.toolforge.org"
TOOL_USER = "tools.difoolbot"
# Toolforge jobs that never edit as DifoolBot (a running one doesn't block a save).
READ_ONLY_JOBS = {"detect-promo"}
API = "https://www.wikidata.org/w/api.php"
UA = "DifoolBot deconflate sync_run (https://www.wikidata.org/wiki/User:DifoolBot)"
SAVE_MAX_LAG = 5          # seconds: --auto saves only at or below this lag
LAG_WAIT_MINUTES = 15     # --auto re-checks a high lag this long before draining


def ran_today(subset: str, shard: str, today: str) -> str | None:
    """Subject of today's run/drain commit for this subset+shard, if any."""
    out = subprocess.run(
        ["git", "log", "--since=3 days ago", "--format=%s"],
        cwd=REPO_ROOT, capture_output=True, text=True).stdout
    for subj in out.splitlines():
        for label in ("run", "drain"):
            if subj == f"deconflate {subset} {label} {today} (shard {shard})":
                return subj
    return None


def toolforge_busy() -> tuple[bool | None, str]:
    """(busy, info): busy is True when a DifoolBot job is running on Toolforge,
    None when Toolforge could not be asked (treated as busy by --auto)."""
    try:
        p = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", TOOLFORGE_SSH,
             f"sudo -niu {TOOL_USER} toolforge jobs list"],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"ssh failed: {exc}"
    if p.returncode:
        return None, f"ssh exit {p.returncode}: {p.stderr.strip()[:200]}"
    running = []
    for line in p.stdout.splitlines():
        cols = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cols) >= 3 and cols[2].startswith("Running") and cols[0] not in READ_ONLY_JOBS:
            running.append(f"{cols[0]} ({cols[2]})")
    return (bool(running), ", ".join(running) or "no DifoolBot job running")


def current_lag() -> float | None:
    """The lag an edit is judged by, in seconds (None if unknown). Asked with a
    POST: Wikidata then also counts the query-service lag (queryserviceLag/60),
    which a GET leaves out -- a GET can say 0.2 s while every edit is refused."""
    import requests
    try:
        r = requests.post(API, data={"action": "query", "format": "json",
                                     "maxlag": "-1"},
                          headers={"User-Agent": UA}, timeout=30)
        err = r.json().get("error", {})
        return float(err["lag"]) if err.get("code") == "maxlag" else 0.0
    except (requests.RequestException, ValueError, KeyError):
        return None


def auto_mode(dry: bool) -> str:
    """'save' or 'drain' for --auto: drain when Toolforge is (maybe) busy as
    DifoolBot, or when the lag stays above SAVE_MAX_LAG for LAG_WAIT_MINUTES."""
    busy, info = toolforge_busy()
    print(f"  Toolforge: {info}")
    if busy is not False:
        print("  -> DRAIN (Toolforge busy or unknown)")
        return "drain"
    waited = 0
    while True:
        lag = current_lag()
        print(f"  Wikidata lag: {lag if lag is not None else 'unknown'} s")
        if lag is not None and lag <= SAVE_MAX_LAG:
            print("  -> SAVE")
            return "save"
        if dry or waited >= LAG_WAIT_MINUTES:
            print("  -> DRAIN (lag too high)")
            return "drain"
        time.sleep(180)
        waited += 3


def print_progress(subset: str, shard: str) -> None:
    """How much of this machine's shard is left; a banner once it is finished."""
    env_path = str(REPO_ROOT / "projects")
    if env_path not in sys.path:
        sys.path.insert(0, env_path)
    try:
        from viaf_deconflate.deconflate import redirect_scan_progress
        total, left = redirect_scan_progress(subset, shard)
    except Exception as exc:  # progress is informational only
        print(f"(progress unavailable: {exc})")
        return
    if left == 0:
        bar = "=" * 70
        print(f"\n{bar}\nSHARD {shard} FINISHED: all {total} items processed.\n"
              f"Switch machine.conf to the other shard (e.g. 0/2) or drop the shard.\n{bar}")
    else:
        print(f"\nshard {shard}: {total - left} of {total} items processed, "
              f"{left} left.")


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--save", action="store_true",
                    help="apply and SAVE edits (default: cheap capped preview)")
    ap.add_argument("--drain", action="store_true",
                    help="classify the full shard WITHOUT saving (spends the VIAF "
                         "budget, settles the clean LIVE_VIAF_OK items) and ignore "
                         "maxlag -- for a high-lag window when edits won't succeed "
                         "but you don't want the day's VIAF quota to expire unused")
    ap.add_argument("--subset", choices=["multi", "long"], default="multi",
                    help="redirect-scan subset (default multi)")
    ap.add_argument("--shard", default=None,
                    help="override the machine.conf shard, e.g. 0/2")
    ap.add_argument("--job", action="store_true",
                    help="Toolforge: submit deconflate as a `toolforge jobs run` "
                         "job (heavy part) instead of running it here; git stays local")
    ap.add_argument("--auto", action="store_true",
                    help="unattended: skip if this shard already had a run/drain "
                         "today; else SAVE when no DifoolBot job runs on Toolforge "
                         f"and the lag is <= {SAVE_MAX_LAG} s, otherwise DRAIN")
    ap.add_argument("--no-page", action="store_true",
                    help="do not update User:Difool/viaf_deconflation afterwards")
    ap.add_argument("--no-git", action="store_true", help="skip all git steps")
    ap.add_argument("--dry-run", action="store_true",
                    help="print every command without executing")
    args, passthrough = ap.parse_known_args()

    if sum((args.save, args.drain, args.auto)) > 1:
        sys.exit("--save, --drain and --auto are mutually exclusive.")
    if args.auto and args.job:
        sys.exit("--auto is for the local machine (it asks Toolforge over ssh).")

    # A single-dash flag (e.g. -job for --job) is silently forwarded to deconflate
    # and misbehaves; catch the likely typo instead of running the wrong mode.
    typo = [a for a in passthrough
            if len(a) >= 2 and a[0] == "-" and a[1] != "-" and a[1].isalpha()]
    if typo:
        sys.exit("unknown single-dash option(s): " + ", ".join(typo)
                 + " -- wrapper flags take two dashes. Did you mean "
                 + ", ".join("-" + t for t in typo) + "?")

    shard = args.shard or read_shard()
    if not shard:
        sys.exit(
            "no shard configured. Create it once, e.g.:\n"
            f"    echo 1/2 > {CONF}\n"
            "(use 0/2 on one machine and 1/2 on the other), or pass --shard I/M.")

    today = date.isoformat(date.today())
    host = socket.gethostname()
    dry = args.dry_run

    # Budget: use the whole day's VIAF quota unless the caller overrode it. No
    # reserve (the add-bot cron / UI tool don't need headroom for these runs), and
    # lift the self-cap above the ~1000/day so VIAF's own day counter is the stop.
    extra = list(passthrough)
    if "--min-day-remaining" not in extra:
        extra += ["--min-day-remaining", "0"]
    if "--max-viaf-calls" not in extra:
        extra += ["--max-viaf-calls", "1100"]

    lock = acquire_lock()
    if lock is None:
        sys.exit("another sync_run.py is already running on this machine -- "
                 "not starting a second instance.")

    print(f"deconflate {args.subset} shard {shard} on {host}"
          + (" (auto)" if args.auto else ""))

    # 1. sync in: commit any pending state so the merge is clean, then pull.
    if not args.no_git:
        git("add", "projects/viaf_deconflate/output", dry=dry, allow_fail=True)
        if dry or has_staged_changes():
            git("commit", "-m", f"deconflate state pre-sync {today}",
                dry=dry, allow_fail=True)
        git("pull", "--no-rebase", "--no-edit", dry=dry)

    # --auto: once a day, and pick save or drain from Toolforge + lag.
    if args.auto:
        done = ran_today(args.subset, shard, today)
        if done:
            print(f"already ran today ({done}) -- nothing to do.")
            return
        args.save = auto_mode(dry) == "save"
        args.drain = not args.save

    # Mode: real save / drain (classify full shard, no save, ignore lag) / preview.
    if args.save:
        edit_flags, mode = ["--apply", "--save"], "SAVE"
    elif args.drain:
        edit_flags, mode = ["--apply", "--ignore-maxlag"], "DRAIN"
    else:
        edit_flags, mode = ["--apply", "--max-items", "10"], "preview"
    scan = ["--redirect-scan", args.subset, "--shard", shard, *edit_flags, *extra]
    writes_state = args.save or args.drain
    print(f"mode: {mode}")

    # 2. run it -- directly here, or as a Toolforge job.
    if args.job:
        jobname = f"deconflate-{args.subset}"
        # Absolute path, not $HOME/...: the command is handed to `toolforge jobs`
        # via subprocess (no shell), so $HOME would stay literal and the job's
        # `bash $HOME/...` would not resolve. PROJECT is already absolute.
        inner = f"bash {PROJECT / 'toolforge_run.sh'} " + " ".join(scan)
        run(["toolforge", "jobs", "delete", jobname], dry=dry, allow_fail=True, check=False)
        run(["toolforge", "jobs", "run", jobname, "--image", "python3.11",
             "--wait", "--command", inner], dry=dry)
    else:
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(REPO_ROOT / "projects"), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
        run([sys.executable, "projects/viaf_deconflate/deconflate.py", *scan],
            env=env, dry=dry)

    # 3. push state -- when a save or a drain could have changed it (a drain
    # settles the clean LIVE_VIAF_OK items to checked.txt, worth syncing).
    if not args.no_git and writes_state:
        label = "run" if args.save else "drain"
        git("add", "projects/viaf_deconflate/output", dry=dry, allow_fail=True)
        if dry or has_staged_changes():
            git("commit", "-m",
                f"deconflate {args.subset} {label} {today} (shard {shard})", dry=dry)
        git("pull", "--no-rebase", "--no-edit", dry=dry)
        git("push", dry=dry)

    # 4. update the review page from the merged state (normal maxlag; a failure
    # just skips it -- the next run catches up).
    if writes_state and not args.no_page and not args.job:
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(REPO_ROOT / "projects"), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
        rc = run([sys.executable, "projects/viaf_deconflate/review_to_wiki.py", "--save"],
                 env=env, dry=dry, allow_fail=True)
        if rc:
            print("review page NOT updated (see above); the next run will retry.")

    if writes_state and not args.job:
        print_progress(args.subset, shard)

    if dry:
        print("dry-run complete (nothing executed).")
    elif args.save:
        print("done.")
    elif args.drain:
        print("\nDRAIN complete: VIAF budget spent, clean (LIVE_VIAF_OK) items "
              "settled to checked.txt and pushed. Edit-needing items were only "
              "previewed -- run with --save when lag is low to apply them.")
    else:
        print("\nPREVIEW ONLY (no --save): capped at --max-items 10, nothing saved "
              "and nothing pushed. Re-run with --save to apply edits and use the "
              "full VIAF budget:\n    python projects/viaf_deconflate/sync_run.py --save")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""One trading shift: runs bot/robo.py every 30 minutes for as long as the market is open.

GitHub's scheduler starts jobs hours late or drops them, so shifts chain themselves: with --chain,
a shift that reaches its time budget (or, overnight and on weekends, sleeps through it waiting for
the open) dispatches the next shift through the GitHub API before it exits. Inside a shift the
timing is ours: a run on the :05 and :35 marks and the robot's files saved and pushed after each
run. The cron entries in the workflow only restart the chain if it ever breaks.

    python3 bot/turno.py               # until the close or --max-minutes
    python3 bot/turno.py --once        # a single run, as before
"""

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRADE_URL = os.environ.get("ROBO_TEST_TRADE_URL") or "https://paper-api.alpaca.markets"


def clock():
    req = urllib.request.Request(TRADE_URL + "/v2/clock", headers={
        "APCA-API-KEY-ID": " ".join(os.environ.get("ALPACA_API_KEY", "").split()),
        "APCA-API-SECRET-KEY": " ".join(os.environ.get("ALPACA_SECRET_KEY", "").split())})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception as e:  # a network blip must not end the shift (and with it the chain)
            if attempt == 2:
                raise
            print("relógio da Alpaca não respondeu (%s); tento de novo" % e)
            time.sleep(20 * (attempt + 1))


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def save(push):
    """Commit and push what the run wrote (the workflow's old save step, once per run)."""
    def git(*a):
        return subprocess.run(["git"] + list(a), cwd=ROOT, capture_output=True, text=True)

    git("add", "trader", "painel")
    if git("diff", "--cached", "--quiet").returncode == 0:
        return
    git("commit", "-m", "robô: rodada %s" % dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"))
    if push:
        for _ in range(3):
            # on a conflict this round's files win (they are the newest state); a failed rebase is
            # always aborted, or its conflict markers break every later run of the shift (12/29)
            if git("pull", "--rebase", "-X", "theirs", "--quiet").returncode != 0:
                git("rebase", "--abort")
            elif git("push", "--quiet").returncode == 0:
                return
            time.sleep(5)
        print("aviso: não consegui enviar o estado ao GitHub", file=sys.stderr)
        # start the next run from GitHub's copy rather than from a commit that cannot be pushed
        if git("fetch", "--quiet", "origin").returncode == 0:
            git("reset", "--hard", "--quiet", "@{u}")


def dispatch_next():
    """Queue the next shift (workflow_dispatch is the one event GITHUB_TOKEN may start)."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo or not token:
        print("aviso: sem GITHUB_REPOSITORY/GITHUB_TOKEN; o próximo turno não foi agendado", file=sys.stderr)
        return
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/actions/workflows/robo.yml/dispatches" % repo,
        data=json.dumps({"ref": "main", "inputs": {"turno": "true"}}).encode(), method="POST",
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=30).close()
        print("próximo turno agendado")
    except Exception as e:  # never fail the shift over this; cron restarts the chain
        print("aviso: não consegui agendar o próximo turno (%s)" % e, file=sys.stderr)


def run_robot(args):
    # a fresh process each time, so code merged during the shift is picked up on the next run
    subprocess.run([sys.executable, os.path.join(ROOT, "bot", "equipe.py")] + args, cwd=ROOT)


def next_slot(now, minutes=(5, 35)):
    """The next :05 or :35 after now."""
    for add in range(0, 61):
        t = (now + dt.timedelta(minutes=add)).replace(second=0, microsecond=0)
        if t > now and t.minute in minutes:
            return t
    return now + dt.timedelta(minutes=30)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run the robot through one market session.")
    ap.add_argument("--once", action="store_true", help="a single run")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-minutes", type=float, default=340, help="stop after this long (job limit is 360)")
    ap.add_argument("--no-push", action="store_true", help="commit only (tests)")
    ap.add_argument("--chain", action="store_true", help="queue the next shift instead of stopping")
    a = ap.parse_args(argv)
    robot_args = ["--dry-run"] if a.dry_run else []
    if a.dry_run:
        a.chain = False  # a simulated shift must not queue a real one
    if a.once:
        run_robot(robot_args)
        save(not a.no_push)
        return 0
    deadline = time.monotonic() + a.max_minutes * 60
    try:
        return shift(a, robot_args, deadline)
    finally:
        # even when this shift dies, the next one is queued: the cron backup misses whole days
        if a.chain:
            dispatch_next()


def shift(a, robot_args, deadline):
    ran_today = False
    while time.monotonic() < deadline:
        try:
            c = clock()
        except Exception as e:
            print("sem relógio da Alpaca (%s); espero 5 minutos" % e)
            time.sleep(min(300, max(deadline - time.monotonic(), 0)))
            continue
        now = ts(c["timestamp"])
        if c["is_open"] or a.chain:
            # the team works around the clock; the gestor inside it only trades while the market is open
            run_robot(robot_args)
            save(not a.no_push)
            ran_today = True
            wake = next_slot(dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10))
        else:
            opens = ts(c["next_open"])
            if not a.chain and (ran_today or opens.date() != now.date()):
                print("bolsa fechada; fim do turno")
                return 0
            wake = opens + dt.timedelta(minutes=2)
            print("bolsa abre às %s; esperando" % opens.isoformat())
        wait = (wake - dt.datetime.now(dt.timezone.utc)).total_seconds()
        if time.monotonic() + wait >= deadline:
            if a.chain:
                time.sleep(max(deadline - time.monotonic(), 0))
            break
        time.sleep(max(wait, 5))
    if not a.chain:
        print("fim do tempo deste turno; o próximo turno agendado continua")
    return 0


if __name__ == "__main__":
    sys.exit(main())

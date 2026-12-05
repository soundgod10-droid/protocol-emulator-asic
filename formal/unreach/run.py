"""Run the unreachability proof jobs written by formal/unreach/instrument.py and check their results.

Usage: python formal/unreach/run.py [--build formal/unreach/build] [--results results.json] [--jobs a,b]
                                    [--prune coverage_holes.csv [--derived derived.csv] [--rounds 60]]

Each job folder <build>/<job>/ holds <job>.sby. A tooth job (first line of its .sby says "expected counterexample")
must FAIL with a counterexample: it shows that a wrong exclusion (a point the tests reach) is caught. Every other
job must PASS (every assertion proved unreachable by k-induction). results.json maps each job to its SymbiYosys
status (PASS, FAIL, UNKNOWN, ERROR, TIMEOUT); coverage/scope.py --proofs reads it.

--prune derives the exclusion list from the holes of the coverage run (coverage/scope.py --holes), in two passes:
  1. triage: instrument.py --mode cover writes one bounded cover job per copy into <build>/triage; every point
     whose cover is reached is reachable and is dropped (<build>/dropped.txt).
  2. proof: instrument.py --mode prove --drop writes the unreach_* jobs with the rest. A job that does not PASS
     names the assertions that failed (a counterexample from reset, or an induction that does not close: either
     way the point is not proved); those points are dropped, the job is written and run again, until it passes or
     the rounds are used up.
The points of the passing jobs are the derived list (--derived; columns point, proof, source, reason; a point of
the loop copy needs both loop jobs). A point that is not proved stays a hole in the chip figure: a dropped point is
no failure. The script returns 1 if a tooth does not fail, a job of an explicit list does not pass, or a derived
job cannot run (ERROR). A derived job that reaches its time limit proves nothing: its points stay holes.
"""

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FAILED = re.compile(r"(?:Assert failed in \S+: |failed assertion \S+\.)(pt_\d+)\b")
REACHED = re.compile(r"[Rr]eached cover statement \S+\.(pt_\d+)\b")


def jobs_in(build, want=()):
    if not os.path.isdir(build):
        return []
    return [j for j in sorted(os.listdir(build))
            if os.path.isfile(os.path.join(build, j, j + ".sby")) and (not want or j in want)]


def is_tooth(build, job):
    sby = os.path.join(build, job, job + ".sby")
    return "expected counterexample" in open(sby, encoding="utf-8").readline()


SBY = os.environ.get("SBY", "sby")      # the SymbiYosys command (yowasp-sby on a workstation without the OSS CAD Suite)
SBY_ARGS = os.environ.get("SBY_ARGS", "").split()   # e.g. --yosys yowasp-yosys --smtbmc yowasp-yosys-smtbmc


def run_job(build, job, timeout):
    t0 = time.time()
    try:
        # sby's own output goes to <job>/sby.out, so that a job that stops before it writes a status can be read
        with open(os.path.join(build, job, "sby.out"), "w", encoding="utf-8") as out:
            subprocess.run([SBY, *SBY_ARGS, "-f", job + ".sby"], cwd=os.path.join(build, job), timeout=timeout,
                           stdout=out, stderr=subprocess.STDOUT)
        status_file = os.path.join(build, job, job, "status")
        status = open(status_file).read().split()[0] if os.path.isfile(status_file) else "ERROR"
    except subprocess.TimeoutExpired:
        status = "TIMEOUT"
    if status == "ERROR":
        tail = open(os.path.join(build, job, "sby.out"), encoding="utf-8", errors="replace").read().splitlines()[-6:]
        print("\n".join("    %s: %s" % (job, ln) for ln in tail))
    return status, time.time() - t0


def read_log(build, job):
    log = os.path.join(build, job, job, "logfile.txt")
    return open(log, encoding="utf-8", errors="replace").read() if os.path.isfile(log) else ""


def points_of(build, job):
    """{label: (point id, source text)} from the job's points.txt (instrument.py)."""
    out, path = {}, os.path.join(build, job, "points.txt")
    if not os.path.isfile(path):
        return out
    lines = open(path, encoding="utf-8").read().splitlines()
    for k, ln in enumerate(lines):
        m = re.match(r"^(pt_\d+) (\S+)$", ln)
        if m:
            src = lines[k + 2].strip() if k + 2 < len(lines) else ""
            out[m.group(1)] = (m.group(2), src[len("src : "):] if src.startswith("src : ") else "")
    return out


def instrument(args, mode, out, drop):
    cmd = [args.python, os.path.join(HERE, "instrument.py"), "--holes", args.prune, "--mode", mode, "--out", out,
           "--src", args.src]
    if drop:
        cmd += ["--drop", drop]
    subprocess.run(cmd, check=True)


def write_derived(path, build, results, dropped):
    by_pid = {}
    for job, status in sorted(results.items()):
        if job.startswith("unreach_"):
            for pid, src in points_of(build, job).values():
                by_pid.setdefault(pid, {"src": src, "jobs": {}})["jobs"][job] = status
    rows = []
    for pid in sorted(by_pid):
        jobs = by_pid[pid]["jobs"]
        need = {"unreach_loop_usb", "unreach_loop_eth"} if pid.startswith("loop:") else {"unreach_" + pid.split(":")[0]}
        if need <= set(jobs) and all(s == "PASS" for s in jobs.values()):
            rows.append([pid, "+".join(sorted(jobs)), by_pid[pid]["src"],
                         "proved unreachable in the chip: k-induction of the instrumented copy with free ports and pins"])
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["point", "proof", "source", "reason"])
        w.writerows(rows)
    print("derived exclusions: %d point(s) proved unreachable, %d dropped (reached or not proved); %s"
          % (len(rows), len(dropped), path))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", default="formal/unreach/build")
    ap.add_argument("--results", default="formal/unreach/build/results.json")
    ap.add_argument("--jobs", default="")
    ap.add_argument("--timeout", type=int, default=3000)
    ap.add_argument("--prune", help="holes CSV (coverage/scope.py --holes): derive the exclusion list from it")
    ap.add_argument("--derived", default="formal/unreach/build/derived_exclusions.csv")
    ap.add_argument("--rounds", type=int, default=60)
    ap.add_argument("--src", default="src")
    ap.add_argument("--python", default=sys.executable)
    args = ap.parse_args()
    want = set(j for j in args.jobs.split(",") if j)
    results, bad, dropped = {}, [], set()
    dropped_path = os.path.join(args.build, "dropped.txt")

    def save_dropped():
        open(dropped_path, "w", encoding="utf-8").write("\n".join(sorted(dropped)) + "\n")

    if args.prune:
        triage = os.path.join(args.build, "triage")
        instrument(args, "cover", triage, None)
        for job in jobs_in(triage):
            status, dt = run_job(triage, job, args.timeout)
            pts = points_of(triage, job)
            reached = {pts[lab][0] for lab in set(REACHED.findall(read_log(triage, job))) if lab in pts}
            dropped |= reached
            print("%-28s cover    %-7s %6.0f s   %d of %d point(s) reached: reachable, not excluded"
                  % (job, status, dt, len(reached), len(pts)))
        save_dropped()
        instrument(args, "prove", args.build, dropped_path)

    for job in jobs_in(args.build, want):
        tooth = is_tooth(args.build, job)
        derived = bool(args.prune) and job.startswith("unreach_")
        rounds = 0
        while True:
            status, dt = run_job(args.build, job, args.timeout)
            rounds += 1
            if derived and status not in ("PASS", "ERROR", "TIMEOUT") and rounds < args.rounds:
                pts = points_of(args.build, job)
                new = {pts[lab][0] for lab in set(FAILED.findall(read_log(args.build, job))) if lab in pts}
                if new:
                    print("%-28s round %2d %-7s %6.0f s   %d point(s) not proved, dropped"
                          % (job, rounds, status, dt, len(new)))
                    dropped |= new
                    save_dropped()
                    instrument(args, "prove", args.build, dropped_path)
                    continue
            break
        results[job] = status
        ok = (status == "FAIL") if tooth else (status == "PASS")
        # A derived job that does not pass (a counterexample, an open induction or the time limit) proves nothing:
        # its points stay holes in the chip figure. Only a job that cannot run (ERROR) is a failure of the check.
        note = "" if ok else ("   <- not proved: its points stay holes" if derived and status != "ERROR"
                              else "   <- unexpected")
        print("%-28s %-8s %-7s %6.0f s   %d point(s)%s" % (job, "tooth" if tooth else "proof", status, dt,
                                                           len(points_of(args.build, job)), note))
        if not ok and (not derived or status == "ERROR"):
            bad.append(job)
    json.dump(results, open(args.results, "w"), indent=1, sort_keys=True)
    if args.prune:
        write_derived(args.derived, args.build, results, dropped)
    if not results:
        print("no jobs found in %s" % args.build)
        return 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

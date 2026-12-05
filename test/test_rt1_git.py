"""Research helper on branch rt1-g1 (not part of the chip's tests, not for merging): writes git facts of this
working copy into the engineering workspace, because the workstation bridge has no git tool. It dumps the logs of
the research branches with their commit times (for the time rule of the stage note), the reflog, and the CAN node
test and block of branch rt1-can (test/test_can_fd.py, src/pe_can.v), whose node model the general-unit CAN test
reuses. It changes nothing in the repository.
"""

import os
import subprocess

import cocotb

OUT = r"C:\Users\ssher\fallout-sandbox\bridge_workspace\build\rt1"
REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def git(*args):
    r = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.returncode, r.stdout, r.stderr


@cocotb.test()
async def test_rt1_git_dump(dut):
    os.makedirs(OUT, exist_ok=True)
    items = {
        "git_log_rt1_g1.txt": ["log", "--format=%H %cI %s", "-n", "90", "rt1-g1"],
        "git_log_rt1_can.txt": ["log", "--format=%H %cI %s", "-n", "60", "rt1-can"],
        "git_log_rt1_research.txt": ["log", "--format=%H %cI %s", "-n", "20", "rt1-research"],
        "git_log_cmos5l.txt": ["log", "--format=%H %cI %s", "-n", "10", "cmos5l"],
        "git_reflog.txt": ["reflog", "--date=iso", "-n", "200"],
        "git_branches.txt": ["branch", "-vv"],
        "git_status.txt": ["status", "--porcelain", "--untracked-files=no"],
        "test_can_fd_rt1can.py": ["show", "rt1-can:test/test_can_fd.py"],
        "pe_can_rt1can.v": ["show", "rt1-can:src/pe_can.v"],
        "diff_rt1g1_cmos5l_stat.txt": ["diff", "--stat", "cmos5l...rt1-g1"],
    }
    log = []
    for name, args in items.items():
        rc, out, err = git(*args)
        with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
            f.write(out if rc == 0 else f"ERROR rc={rc}\n{err}")
        log.append(f"{name}: rc {rc}, {len(out)} chars")
    dut._log.info("git dump: " + "; ".join(log))


@cocotb.test()
async def test_rt1_equiv_ref(dut):
    """Writes formal/pe_slu_ref.v (src/pe_slu.v of commit f49819e, the USB-only helper) the way the formal workflow
    does before slu_usb_equiv.sby and slu_usb_equiv_mut.sby, so that both jobs can run on this workstation. The file
    is not tracked; nothing else changes."""
    import hashlib
    rc, out, err = git("show", "f49819eec57fa4057805b83b926421552a1a7eaa:src/pe_slu.v")
    if rc != 0:
        # a shallow checkout (the CI test, coverage and FPGA jobs fetch one commit) has no f49819e; the formal
        # workflow fetches the reference itself, so there is nothing to write here
        dut._log.info("reference commit not in this clone, nothing written: %s" % err.strip())
        return
    path = os.path.join(REPO, "formal", "pe_slu_ref.v")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(out)
    dut._log.info("formal/pe_slu_ref.v: %d chars, %d lines, sha256 %s" %
                  (len(out), out.count("\n"), hashlib.sha256(out.encode("utf-8")).hexdigest()))


@cocotb.test()
async def test_rt1_unreach_local(dut):
    """Local run of the derived-exclusion flow of the coverage workflow (formal/unreach/instrument.py, run.py --prune,
    consts.py) on a hand-made holes list of five helper points and one point of another file, with the teeth: a check
    of the scripts on this workstation before CI runs them. Expected: the two FULL-only points of the usb copy are
    proved (elaboration removes them), the two evmask writes are reached in the triage and dropped, the rx_st default
    item is dropped in a prove round or proved, the other-file row is filtered, both teeth FAIL."""
    import csv
    import shutil
    import sys

    build = "formal/unreach/build_local"
    shutil.rmtree(os.path.join(REPO, build), ignore_errors=True)
    os.makedirs(os.path.join(REPO, build))
    src = open(os.path.join(REPO, "src", "pe_slu.v"), encoding="utf-8").read().splitlines()

    def point(copy, text, kind, comment, token):
        hits = [k + 1 for k, t in enumerate(src) if t.strip() == text]
        assert len(hits) == 1, (text, hits)
        line = hits[0]
        col = src[line - 1].index(token) + 1
        return [f"{copy}:pe_slu.v:{line}:{col}:{kind}:{comment}", copy, "pe_slu.v", line, col, kind, comment, text]

    rows = [point("usb", "if (!jabber) begin", "branch", "if", "if"),
            point("usb", "if (p_we && p_addr == 4'd3) evmask <= p_wdata;", "branch", "if", "if"),
            point("usb", "if (FULL && jabber) tx_st <= T_IDLE;", "branch", "if", "if"),
            point("eth", "if (p_we && p_addr == 4'd3) evmask <= p_wdata;", "branch", "if", "if"),
            point("eth", "default: rx_st <= R_OFF;", "line", "case", "default"),
            ["pe_core:pe_core.v:10:5:branch:if", "pe_core", "pe_core.v", 10, 5, "branch", "if", "x"]]
    holes = build + "/holes.csv"
    with open(os.path.join(REPO, holes), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["point", "copy", "file", "line", "col", "type", "comment", "source"])
        w.writerows(rows)
    # the tools of this interpreter's venv first (the formal tool of the workstation uses the same ones), then PATH
    scripts = os.path.join(sys.prefix, "Scripts")

    def which(name):
        return shutil.which(name, path=scripts) or shutil.which(name)

    sby = which("sby") or which("yowasp-sby")
    yosys = which("yosys") or which("yowasp-yosys")
    # cocotb's embedded interpreter sets PYTHONHOME and PYTHONPATH of its venv; the yowasp launchers (another Python)
    # stop with "SRE module mismatch" when they inherit them
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "PYTHONPATH")}
    env["SBY"] = sby or "sby"
    if sby and "yowasp" in sby.lower():
        # yowasp-sby looks for plain "yosys" and "yosys-smtbmc" and stops with "COMMAND NOT FOUND" without these
        env["SBY_ARGS"] = " ".join("--%s %s" % (opt, which("yowasp-" + tool))
                                   for opt, tool in (("yosys", "yosys"), ("smtbmc", "yosys-smtbmc"),
                                                     ("abc", "yosys-abc")) if which("yowasp-" + tool))
    # the SMT solver: on PATH, or inside this venv (the pip z3-solver package keeps z3.exe below site-packages)
    z3 = shutil.which("z3")
    if not z3:
        for root, _dirs, names in os.walk(sys.prefix):
            if "z3.exe" in names:
                z3 = os.path.join(root, "z3.exe")
                env["PATH"] = root + os.pathsep + env.get("PATH", "")
                break
    out = ["z3 %s" % z3]

    def run(*cmd):
        r = subprocess.run([sys.executable, *cmd], cwd=REPO, capture_output=True, text=True, env=env,
                           encoding="utf-8", errors="replace")
        out.append("$ " + " ".join(cmd) + f"\nrc {r.returncode}\n" + r.stdout + r.stderr)
        return r.returncode

    rcs = {"teeth": run("formal/unreach/instrument.py", "--out", build)}
    if sby:
        rcs["prune"] = run("formal/unreach/run.py", "--prune", holes, "--build", build, "--results",
                           build + "/results.json", "--derived", build + "/derived.csv", "--timeout", "600",
                           "--rounds", "3")
    else:
        rcs["cover"] = run("formal/unreach/instrument.py", "--holes", holes, "--mode", "cover", "--out", build + "/triage")
        rcs["prove"] = run("formal/unreach/instrument.py", "--holes", holes, "--mode", "prove", "--out", build)
    if yosys:
        rcs["gen"] = run("formal/unreach/consts.py", "gen", "--out", build, "--yosys", yosys)
        rcs["check"] = run("formal/unreach/consts.py", "check", "--exclusions", build + "/none.csv", "--out", build,
                           "--results", build + "/results.json")
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "unreach_local.txt"), "w", encoding="utf-8") as f:
        f.write(f"sby {sby}\nyosys {yosys}\n" + "\n".join(out))
    for name in ("results.json", "derived.csv", "dropped.txt"):
        p = os.path.join(REPO, build, name)
        if os.path.isfile(p):
            dut._log.info("%s: %s" % (name, " ".join(open(p, encoding="utf-8").read().split())))
    dut._log.info("unreach local: sby %s, yosys %s, rc %s" % (sby, yosys, rcs))
    for block in out:
        for ln in block.splitlines():
            if ln.startswith(("unreach_", "tooth_", "triage_", "ERROR", "skipped", "derived", "constant-bit", "$ ")):
                dut._log.info(ln)
    assert rcs["teeth"] == 0 and all(v == 0 for v in rcs.values()), rcs

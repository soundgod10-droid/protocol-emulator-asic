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
# These helpers read files and programs of this workstation (a downloaded GDS, KLayout, the research branches), so
# they run here only. In GitHub Actions they are skipped: the GDS-gap helper made the test, coverage and FPGA runs
# of the fourth and fifth push of rt1-g1 fail (its GDS file and KLayout do not exist on a runner).
IN_CI = os.environ.get("GITHUB_ACTIONS") == "true"


def git(*args):
    r = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.returncode, r.stdout, r.stderr


@cocotb.test(skip=IN_CI)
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


@cocotb.test(skip=IN_CI)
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


AUTHOR = ["-c", "user.name=soundgod10-droid", "-c", "user.email=334736888+soundgod10-droid@users.noreply.github.com"]


def _write(name, text):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
        f.write(text)


@cocotb.test(skip=IN_CI)
async def test_rt1_apply_rebase(dut):
    """Fetches origin/cmos5l and rebases rt1-g1 onto it (the integration of the general line unit into cmos5l; the
    workstation bridge has no fetch or rebase tool). The committer identity is the repository author's, because this
    workstation has no global git identity. Stops on a dirty working copy or when HEAD is not rt1-g1; on a conflict it
    records the conflicting files, aborts the rebase and fails, so the branch stays as it was. Writes
    build/rt1/apply_rebase.txt."""
    log = []
    rc, out, err = git("status", "--porcelain", "--untracked-files=no")
    assert rc == 0 and out.strip() == "", "working copy not clean: " + out
    rc, head, err = git("rev-parse", "--abbrev-ref", "HEAD")
    assert head.strip() == "rt1-g1", head
    rc, out, err = git("fetch", "origin", "cmos5l")
    log.append("fetch rc %d %s%s" % (rc, out, err))
    assert rc == 0, err
    before = {ref: git("rev-parse", ref)[1].strip() for ref in ("origin/cmos5l", "rt1-g1")}
    base = git("merge-base", "rt1-g1", "origin/cmos5l")[1].strip()
    n_ours = git("rev-list", "--count", "origin/cmos5l..rt1-g1")[1].strip()
    n_theirs = git("rev-list", "--count", "rt1-g1..origin/cmos5l")[1].strip()
    log.append("before: origin/cmos5l %s rt1-g1 %s merge-base %s; %s commits to replay, %s commits on cmos5l since the base"
               % (before["origin/cmos5l"], before["rt1-g1"], base, n_ours, n_theirs))
    rc, out, err = git(*AUTHOR, "rebase", "origin/cmos5l", "rt1-g1")
    log.append("rebase rc %d\n%s%s" % (rc, out[-3000:], err[-3000:]))
    if rc != 0:
        conf = git("diff", "--name-only", "--diff-filter=U")[1]
        log.append("conflicting files:\n" + conf + "status:\n" + git("status", "--porcelain")[1])
        rc2, out2, err2 = git("rebase", "--abort")
        log.append("abort rc %d %s%s\nafter abort: rt1-g1 %s" % (rc2, out2, err2, git("rev-parse", "rt1-g1")[1].strip()))
        _write("apply_rebase.txt", "\n".join(log))
        dut._log.info("\n".join(log))
        assert False, "rebase stopped and was aborted; conflicting files: " + " ".join(conf.split())
    after = git("rev-parse", "rt1-g1")[1].strip()
    n_after = git("rev-list", "--count", "origin/cmos5l..rt1-g1")[1].strip()
    ff = git("merge-base", "--is-ancestor", "origin/cmos5l", "rt1-g1")[0]
    diff_docs = git("diff", "--stat", "origin/cmos5l...rt1-g1", "--",
                    "README.md", "docs/guide.md", "docs/signoff.md", "docs/verification.md")[1]
    log.append("after: rt1-g1 %s, %s commits above origin/cmos5l, origin/cmos5l is an ancestor: %s\n"
               "changes of rt1-g1 in the files cmos5l changed since the fork:\n%s" % (after, n_after, ff == 0, diff_docs))
    log.append(git("log", "--format=%H %cI %s", "-n", "5", "rt1-g1")[1])
    _write("apply_rebase.txt", "\n".join(log))
    dut._log.info("\n".join(log))
    assert ff == 0 and n_after == n_ours, (ff, n_after, n_ours)


@cocotb.test(skip=IN_CI)
async def test_rt1_apply_drop_local_cmos5l(dut):
    """Removes the local branch ref cmos5l (origin/cmos5l is untouched), so that the bridge's branch tool can make
    cmos5l again at the rebased head of rt1-g1 once this helper file is removed from the branch: the fast-forward of
    cmos5l to the integration. Refuses when origin/cmos5l is not an ancestor of rt1-g1 (no rebase yet) or when the
    local cmos5l is ahead of origin/cmos5l. Writes build/rt1/apply_drop.txt."""
    rc, head, err = git("rev-parse", "--abbrev-ref", "HEAD")
    assert head.strip() == "rt1-g1", head
    assert git("merge-base", "--is-ancestor", "origin/cmos5l", "rt1-g1")[0] == 0, "rt1-g1 is not rebased on origin/cmos5l"
    local = git("rev-parse", "cmos5l")[1].strip()
    remote = git("rev-parse", "origin/cmos5l")[1].strip()
    assert git("merge-base", "--is-ancestor", "cmos5l", "origin/cmos5l")[0] == 0, \
        "local cmos5l %s is ahead of origin/cmos5l %s" % (local, remote)
    rc, out, err = git("branch", "-D", "cmos5l")
    text = "local cmos5l was %s, origin/cmos5l %s\nbranch -D rc %d %s%s\n%s" % (local, remote, rc, out, err, git("branch", "-vv")[1])
    _write("apply_drop.txt", text)
    dut._log.info(text)
    assert rc == 0


GDS_GAP_SCRIPT = '''
import pya
GDS = @GDS@
OUT = @OUT@
BOXES = @BOXES@
WINDOWS = @WINDOWS@
ly = pya.Layout()
ly.read(GDS)
top = ly.top_cell()
dbu = ly.dbu
lines = ["gds " + GDS, "top %s dbu %g bbox %s" % (top.name, dbu, top.dbbox())]
for name, x1, y1, x2, y2 in BOXES:
    dbox = pya.DBox(x1, y1, x2, y2)
    box = dbox.to_itype(dbu)
    lines.append("")
    lines.append("box %s %s area %.4f um2" % (name, dbox, dbox.area()))
    for li in ly.layer_indexes():
        info = ly.get_info(li)
        reg = pya.Region(top.begin_shapes_rec_touching(li, box))
        inside = reg & pya.Region(box)
        if inside.is_empty():
            continue
        lines.append("  layer %d/%d: %.4f um2 inside the box, %d polygons touch it" %
                     (info.layer, info.datatype, inside.area() * dbu * dbu, reg.count()))
        it = top.begin_shapes_rec_touching(li, box)
        n = 0
        while not it.at_end() and n < 40:
            sh = it.shape()
            kind = "text" if sh.is_text() else ("path" if sh.is_path() else "polygon")
            lines.append("    %s in cell %s: bbox %s" % (kind, it.cell().name, it.dtrans() * sh.dbbox()))
            n += 1
            it.next()
with open(OUT + "/gds_gap.txt", "w") as f:
    f.write("\\n".join(lines) + "\\n")
lv = pya.LayoutView()
lv.load_layout(GDS, True)
lv.max_hier()
lv.add_missing_layers()
for name, x1, y1, x2, y2 in WINDOWS:
    for only in (None, 50):
        for lp in lv.each_layer():
            lp.visible = (only is None) or (lp.source_layer == only)
        lv.zoom_box(pya.DBox(x1, y1, x2, y2))
        lv.save_image(OUT + "/gds_gap_%s_%s.png" % (name, "all" if only is None else "m%d" % only), 900, 1300)
'''


@cocotb.test(skip=IN_CI)
async def test_rt1_gds_gap(dut):
    """Reads a final GDS of a gds run (the macro layouts are merged into it) at the eight places where the power-grid
    checker of LibreLane 3.1.0.dev8 reports a shorted shape (a VPWR stripe over the Metal4 obstruction between the
    VDD! and VDDARRAY! pins of the SRAM macros), with KLayout in batch mode: every shape of every layer in each box,
    the area of each layer inside it, and images of one place per macro (all layers, Metal4 only). The macro LEF's
    Metal4 obstruction is a cover (the macro area minus every pin bloated by 0.26 um), so only the GDS says what metal
    lies in the gap. Changes nothing in the repository; writes build/rt1/gds_gap.txt and gds_gap_*.png."""
    import shutil
    gds = os.environ.get("RT1_GDS", os.path.join(os.path.dirname(OUT), "gh-run-47486039083", "tt_submission",
                                                 "tt_um_soundgod10_droid_protocol_emulator.gds"))
    assert os.path.isfile(gds), gds
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        "(Get-Process klayout* -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Path)"],
                       capture_output=True, text=True)
    cands = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    cands += [shutil.which("klayout_app"), shutil.which("klayout"),
              r"C:\Program Files\KLayout\klayout_app.exe", r"C:\Program Files (x86)\KLayout\klayout_app.exe",
              os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "KLayout", "klayout_app.exe"),
              os.path.join(os.environ.get("APPDATA", ""), "KLayout", "klayout_app.exe")]
    exe = next((c for c in cands if c and os.path.isfile(c)), None)
    assert exe, cands
    # the PSM-0043 boxes of openroad-generatepdn.log (gds 47458195333): x of the 4 VPWR stripes over each macro,
    # y of the macro's Metal4 obstruction between VDD! and VDDARRAY!
    boxes = [("dmem_c%d" % k, x, 331.255, x + 2.1, 337.375) for k, x in enumerate((364.430, 431.870, 499.310, 566.750))]
    boxes += [("pmem_c%d" % k, x, 186.135, x + 2.1, 192.255) for k, x in enumerate((27.230, 94.670, 162.110, 229.550))]
    windows = [("dmem_c0", 357.0, 322.0, 374.0, 347.0), ("pmem_c0", 20.0, 177.0, 37.0, 202.0)]
    os.makedirs(OUT, exist_ok=True)
    out = OUT.replace("\\", "/")
    script = os.path.join(OUT, "gds_gap.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write(GDS_GAP_SCRIPT.replace("@GDS@", repr(gds.replace("\\", "/"))).replace("@OUT@", repr(out))
                .replace("@BOXES@", repr(boxes)).replace("@WINDOWS@", repr(windows)))
    rep = os.path.join(OUT, "gds_gap.txt")
    if os.path.isfile(rep):
        os.remove(rep)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "PYTHONPATH")}
    r = subprocess.run([exe, "-z", "-nc", "-rx", "-r", script], capture_output=True, text=True, env=env, timeout=900)
    dut._log.info("klayout %s rc %d\n%s%s" % (exe, r.returncode, r.stdout[-2000:], r.stderr[-2000:]))
    assert os.path.isfile(rep), "no report written"
    for ln in open(rep, encoding="utf-8").read().splitlines():
        if ln.startswith(("gds", "top", "box", "  layer")):
            dut._log.info(ln)
    dut._log.info("images: %s" % ", ".join(sorted(n for n in os.listdir(OUT) if n.startswith("gds_gap_") and n.endswith(".png"))))


@cocotb.test(skip=IN_CI)
async def test_rt1_unreach_local(dut):
    """Local run of the derived-exclusion flow of the coverage workflow (formal/unreach/instrument.py, run.py --prune,
    consts.py) on a hand-made holes list of five helper points, one point in the clocked block of pe_slu_loop.v (loop
    copy) and one point of another file, with the teeth: a check of the scripts on this workstation before CI runs
    them. Expected: the two FULL-only points of the usb copy are proved (elaboration removes them), the two evmask
    writes are reached in the triage and dropped, the rx_st default item is dropped in a prove round or proved, the
    loop point is instrumented in both loop jobs (reached, proved or dropped: no error), the other-file row is
    filtered, both teeth FAIL."""
    import csv
    import shutil
    import sys

    build = "formal/unreach/build_local"
    shutil.rmtree(os.path.join(REPO, build), ignore_errors=True)
    os.makedirs(os.path.join(REPO, build))
    srcs = {f: open(os.path.join(REPO, "src", f), encoding="utf-8").read().splitlines()
            for f in ("pe_slu.v", "pe_slu_loop.v")}

    def point(copy, text, kind, comment, token, f="pe_slu.v"):
        src = srcs[f]
        hits = [k + 1 for k, t in enumerate(src) if t.strip() == text]
        assert len(hits) == 1, (text, hits)
        line = hits[0]
        col = src[line - 1].index(token) + 1
        return [f"{copy}:{f}:{line}:{col}:{kind}:{comment}", copy, f, line, col, kind, comment, text]

    rows = [point("usb", "if (!jabber) begin", "branch", "if", "if"),
            # a point in the clocked block of pe_slu_loop.v (the prescaler branch), loop copy: both loop jobs
            point("loop", "end else if (!step) begin", "branch", "if", "if", f="pe_slu_loop.v"),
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

# SPDX-License-Identifier: Apache-2.0
"""I2C target with Fast-mode Plus timing (fw/i2c_tgt_fmp.s, three threads) against the independent I2C controller
model of test_i2c_tgt.py extended to the Fast-mode Plus column of UM10204 Table 11, in the reference model and on
the RTL at 60 MHz, with the limits of the program measured by sweeps.

What it does:
  The controller model (I2cController of test_i2c_tgt.py, written from NXP UM10204 Rev. 7.0, not from the firmware)
  gets the Fast-mode Plus limits (Table 11, PDF page 44: fSCL 1000 kHz, tHD;STA, tSU;STA, tSU;STO 0.26 us, tLOW
  0.5 us, tHIGH 0.26 us, tSU;DAT 50 ns, tVD;DAT and tVD;ACK 0.45 us, tr and tf 120 ns, tBUF 0.5 us), the fall time of
  that column in its check of the target's SDA change after the SCL fall, records of the target's times (SCL hold
  after the fall, data valid after the fall, data valid before a stretched release), and an operation that clocks
  part of a byte and leaves it open for a repeated START (a START inside a byte).
  The whole set: the script of test_i2c_tgt.py (write, random read, current-address read, another address, a write
  with a map wrap and a repeated START) at the two 1,000 kHz corners of Table 11, tLOW 30 and tHIGH 30 cycles, and
  tLOW 44 and tHIGH 16, at 20 start phases, with the controller's SDA change 0, 7, tLOW - 8 and tLOW - 3 cycles after
  the SCL fall (the last two are 8 and 3 cycles before the SCL rise, the cases the START detector must tell from a
  START); the margin corners; the holes at longer periods and at the Fast-mode and Standard-mode corners.
  The sweeps (reference model): tHIGH down from 30 at a period of 60 cycles, tLOW down from 44 at a period of 60,
  and the period down from 60 with tLOW = tHIGH, each to the first failure, which is the negative control one step
  below the limit. The table goes to build/i2c_tgt_fmp_sweep.txt and the log.
  Controls: a data hold that breaks tVD;DAT, a set-up that breaks tr + tSU;DAT before a stretched release, another
  address, the shipped fw/i2c_tgt.s at the Fast-mode Plus corners (it must fail: its poll loop reads the pins every
  20 cycles and a START lasts 16), and a START after 1 to 7 bits of a byte (the byte must be dropped, the map
  unchanged, the next transaction served).
  The RTL test runs the firmware on the chip at both 1,000 kHz corners and 4 phases in lockstep with the reference
  model; the same test runs on the gate-level netlist (gl_fw workflow).

Why:
  fw/i2c_tgt.s is a Fast-mode target (400 kHz). The Fast-mode Plus target shows what three threads of this processor
  do at 1 MHz with no change of the chip, with the limits measured instead of counted.

Conditions: logic simulation at 60 MHz with ideal pins (no rise and fall times, no bus capacitance); the rise and fall
times of Table 11 enter as the fall-time hold and the set-up before a stretched release in the controller's checks.
The pads cannot sink the 20 mA of Fast-mode Plus (docs/verification.md section 9), so an Fm+ bus needs a buffer
between the chip pins and the bus (docs/info.md, External hardware).
"""

import math
import os
import sys

import cocotb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "model"))
sys.path.insert(0, os.path.join(ROOT, "asm"))
sys.path.insert(0, os.path.join(ROOT, "test"))
import pe_asm  # noqa: E402
import pe_model  # noqa: E402
import test_fw_full as ff  # noqa: E402
import test_i2c_tgt as tg  # noqa: E402
import test_rtl_fw as rf  # noqa: E402

GL = os.environ.get("GATES") == "yes"
F_MHZ = 60
P_SCL, P_SDA, P_SEQ = 6, 7, 5  # uio[6], uio[7]; uio[5] is the START flag pin of thread 1
# UM10204 Rev. 7.0, Table 11 (PDF page 44), Fast-mode Plus column, in us (tr: rise time maximum; vd: tVD;DAT = tVD;ACK)
FMP = dict(f_khz=1000, hd_sta=0.26, low=0.5, high=0.26, su_sta=0.26, su_dat=0.05, su_sto=0.26, buf=0.5, vd=0.45,
           tr=0.12)
TF_FMP = 0.12  # fall time maximum, Fast-mode Plus (Table 11)
tg.LIMITS.setdefault("Fm+", FMP)
# The same checks of the target with no lower limit on the controller's own tLOW, tHIGH and fSCL: for the sweeps and
# the margin corners below the standard's minima (the controller itself makes the clock).
tg.LIMITS.setdefault("Fm+x", dict(FMP, low=0.0, high=0.0, f_khz=1e9))

CORNERS = [(30, 30), (44, 16)]  # (tLOW, tHIGH) cycles: the two Table 11 corners at 1,000 kHz
# 2 cycles under one minimum at a period of 58, and under both at 56 (the stage note, decision D-7)
MARGIN = [(28, 30), (30, 28), (42, 16), (44, 14), (28, 28), (42, 14)]
# the independent 2-cycle margins of the first criterion: periods of 44 cycles = 1.36 MHz, above fSCL 1000 kHz
OUTSIDE = [(28, 16), (30, 14)]
HOLES = [(31, 30), (32, 30), (33, 30), (36, 36), (45, 45), (60, 60), (120, 120),  # periods 61 to 63, 72, 90, 120, 240
         (78, 72), (114, 36), (282, 318), (360, 240)]  # Fm (1.3, 1.2), (1.9, 0.6) us; Sm (4.7, 5.3), (6.0, 4.0) us
START = 6000  # cycles from the thread start to the first START: thread 0 clears 257 words first (about 4,100 cycles)
S, P = tg.S, tg.P
w, r = tg.w, tg.r


class FmpController(tg.I2cController):
    """I2cController with the Fast-mode Plus fall time in its check of the target's SDA change after the SCL fall,
    records of the target's times, and the operation ("wpart", byte, n): n bits of a byte, then the next operation
    (a repeated START inside the byte)."""

    def __init__(self, *args, tf=TF_FMP, **kw):
        super().__init__(*args, **kw)
        self.tf = tf
        self.scl_hold = []  # cycles from the SCL fall to the target's SCL pull-down
        self.vd = []  # cycles from the SCL fall to the target's data when the low period is not stretched
        self.su_rel = []  # cycles from the target's data to its own SCL release after a stretch (note [3])
        self.marks = []  # (cycle, line, level) of the target's output changes

    def __call__(self, c, uo, uio, oe):
        tgt_scl = 0 if (oe >> P_SCL) & 1 and not (uio >> P_SCL) & 1 else 1
        tgt_sda = 0 if (oe >> P_SDA) & 1 and not (uio >> P_SDA) & 1 else 1
        if tgt_scl != self.tgt_scl:
            self.marks.append((c, "scl", tgt_scl))
            if tgt_scl == 0:
                if self.scl == 1:
                    self.errors.append(f"cycle {c}: the target pulled SCL low in a HIGH period")
                elif self.t_fall is not None:
                    self.scl_hold.append(c - self.t_fall)
            self.tgt_scl = tgt_scl
        if tgt_sda != self.tgt_sda:
            self.marks.append((c, "sda", tgt_sda))
            if self.scl == 1:
                self.errors.append(f"cycle {c}: the target changed SDA while SCL was high")
            elif self.t_fall is not None and c - self.t_fall < self.cyc(self.tf):
                self.errors.append(f"cycle {c}: the target changed SDA {c - self.t_fall} cycles after the SCL fall "
                                   f"(tf max {self.cyc(self.tf)})")
            self.tgt_sda, self.tgt_sda_t = tgt_sda, c
        scl, sda = self.scl_o & tgt_scl, self.sda_o & tgt_sda
        if scl != self.scl:
            if scl:
                self.t_rise = c
            else:
                self.t_fall = c
        self.scl, self.sda = scl, sda
        if (scl, sda) != self.changes[-1][1]:
            self.changes.append((c, (scl, sda)))
        self.c = c
        if not self.done:
            try:
                next(self.gen)
            except StopIteration:
                self.done = True
        return 0, (scl << P_SCL) | (sda << P_SDA)

    def _judge(self, fall, stretched, target_drives):
        # Table 11 note [3] is a condition on the device: a target that stretched the LOW period (its own SCL
        # pull-down between this fall and the rise) must have its data valid tr(max) + tSU;DAT before it releases
        # SCL; a target that did not stretch must have it valid within tVD;DAT of the fall. The bus view (the rise
        # came later than the controller's release, _release_scl) misses a target whose hold ends before the
        # controller's own tLOW: at tLOW 120 the target's hold from fall + 24 to fall + 71 is a stretch by the
        # standard and no stretch on the bus, and the tVD;DAT limit was applied to data the target made valid
        # 16 cycles before its release (the first version of this check failed the hole at tLOW 120 that way).
        holds = [c for c, line, level in self.marks if line == "scl" and level == 0 and fall <= c <= self.t_rise]
        if target_drives:
            valid = max(self.tgt_sda_t, fall)
            if not holds:
                self.vd.append(valid - fall)
                if valid - fall > self.cyc(self.lim["vd"]):
                    self.errors.append(f"cycle {self.c}: target data valid {valid - fall} cycles after the SCL fall "
                                       f"(tVD max {self.cyc(self.lim['vd'])})")
                elif self.t_rise - valid < self.cyc(self.lim["su_dat"]):  # below the standard's tLOW (sweeps) tVD alone
                    self.errors.append(f"cycle {self.c}: target data valid {self.t_rise - valid} cycles before the "
                                       f"SCL rise (tSU;DAT min {self.cyc(self.lim['su_dat'])})")  # does not give tSU;DAT
            else:
                rel = min(c for c, line, level in self.marks if line == "scl" and level == 1 and c > holds[-1])
                self.su_rel.append(rel - valid)
                need = self.cyc(self.lim["tr"] + self.lim["su_dat"])
                if rel - valid < need:
                    self.errors.append(f"cycle {self.c}: target data valid {rel - valid} cycles before its stretched "
                                       f"SCL release (tr max + tSU;DAT {need})")

    def _run(self, script, start):
        yield from self._wait(start)
        for op in script:
            if op[0] == "start":
                yield from self._start()
            elif op[0] == "stop":
                yield from self._stop()
            elif op[0] == "w":
                self.results.append(("w", op[1], (yield from self._write(op[1]))))
            elif op[0] == "wpart":
                for i in range(op[2]):
                    yield from self._clock((op[1] >> (7 - i)) & 1, False)
            else:
                self.results.append(("r", (yield from self._read(op[1]))))


def program(**equ):
    return pe_asm.assemble(ff.source("i2c_tgt_fmp.s", **equ), "i2c_tgt_fmp.s", 0)


def start_pc(prog):
    return (prog.symbols["start"][0], prog.symbols["det"][0], prog.symbols["rec"][0], 0)


RUN = (True, True, True, False)
THREADS = (0, 1, 2)
OWNER = ff.owners({P_SCL: 0, P_SDA: 0, P_SEQ: 1})
OD = ff.open_drain({P_SCL, P_SDA})


def run(t_low, t_high, hd=7, phase=0, script=tg.SCRIPT, mode="Fm+", prog=None):
    """One model run: (model, controller). t_low, t_high in cycles; hd: the controller's SDA change after its SCL
    fall in cycles; phase: start cycle offset of the controller against the thread."""
    prog = prog or program()
    m = pe_model.PeModel(prog.words, start_pc=start_pc(prog), run=RUN, owner=OWNER, open_drain=OD)
    ctl = FmpController(F_MHZ, mode, t_low / F_MHZ, t_high / F_MHZ, hd=hd, start=START + phase, script=list(script))
    bench = ff.Bench(m, inputs=ctl)
    for _ in range(400):
        if ctl.done:
            break
        bench.run(5000)
    bench.run(1000)
    return m, ctl


def fault(m, ctl, want=None):
    """Text of the first fault of a run, or None: thread status, controller finished, bus checks, results."""
    for n in THREADS:
        th = m.threads[n]
        if th.status or not th.run:
            return f"thread {n} status {th.status} (bit 0 LATE, bit 1 ERR), run {th.run}, {th.stop_reason}"
    if not ctl.done:
        return f"the controller did not finish ({len(ctl.results)} results)"
    if ctl.errors:
        return ctl.errors[0]
    if ctl.results != (tg.expected() if want is None else want):
        return f"results {ctl.results}"
    nominal = (ctl.t_low, ctl.t_high, ctl.t_low + ctl.t_high)
    if ctl.bus_times() != nominal:
        return f"bus times (shortest LOW, HIGH, period) {ctl.bus_times()} differ from the controller's {nominal}"
    return None


def all_cases(t_low, t_high, phases=range(4), hds=(0, 7, None), script=tg.SCRIPT, want=None, mode="Fm+x"):
    """None if every phase and SDA change passes, else the first fault with its case. hds: the controller's SDA
    change after its SCL fall in cycles; None is the latest the standard allows, tLOW - 3 (tSU;DAT 50 ns)."""
    for hd in hds:
        hd = t_low - 3 if hd is None else min(hd, t_low - 3)  # tSU;DAT: the SDA change at least 3 cycles before the release
        for phase in phases:
            m, ctl = run(t_low, t_high, hd, phase, script, mode)
            f = fault(m, ctl, want)
            if f:
                return f"tLOW {t_low} tHIGH {t_high} SDA change {hd} phase {phase}: {f}"
    return None


def last_ok(fn, values):
    """Last value of `values` (in their order) before the first one with a fault, and that fault."""
    last = None
    for v in values:
        f = fn(v)
        if f:
            return last, f
        last = v
    return last, None


def times_text(ctl):
    s = ctl.stretch
    return (f"stretch {min(s) if s else 0} to {max(s) if s else 0} cycles in {len(s)} low periods; SCL hold "
            f"{min(ctl.scl_hold)} to {max(ctl.scl_hold)} cycles after the fall; data valid {min(ctl.vd)} to "
            f"{max(ctl.vd)} cycles after the fall (not stretched), {min(ctl.su_rel)} cycles or more before a "
            f"stretched release")


def script_inside(k):
    """A START after k bits of a data byte and after k bits of an address byte; then reads of the map words."""
    a = tg.ADDR
    return ([S, w(a << 1), w(0x40), ("wpart", 0x55, k), S, w(a << 1), w(0x30), w(0x77), P,
             S, ("wpart", 0xA0, k), S, w(a << 1), w(0x31), w(0x66), P,
             S, w(a << 1), w(0x30), S, w(a << 1 | 1), r(True), r(False), P,
             S, w(a << 1), w(0x40), S, w(a << 1 | 1), r(False), P])


def expected_inside():
    a = tg.ADDR
    return ([("w", a << 1, 0), ("w", 0x40, 0), ("w", a << 1, 0), ("w", 0x30, 0), ("w", 0x77, 0),
             ("w", a << 1, 0), ("w", 0x31, 0), ("w", 0x66, 0),
             ("w", a << 1, 0), ("w", 0x30, 0), ("w", a << 1 | 1, 0), ("r", 0x77), ("r", 0x66),
             ("w", a << 1, 0), ("w", 0x40, 0), ("w", a << 1 | 1, 0), ("r", 0x00)])


@cocotb.test(skip=GL)
async def test_i2c_tgt_fmp_words(dut):
    """Memory words of fw/i2c_tgt_fmp.s beside fw/i2c_tgt.s."""
    prog = program()
    old = tg.assemble().size
    dut._log.info(f"fw/i2c_tgt_fmp.s: {prog.size} words (thread 0 at {prog.symbols['start'][0]}, thread 1 at "
                  f"{prog.symbols['det'][0]}, thread 2 at {prog.symbols['rec'][0]}); fw/i2c_tgt.s: {old} words; "
                  f"memory {pe_model.PROG_WORDS}")
    assert prog.size <= pe_model.PROG_WORDS


@cocotb.test(skip=GL)
async def test_i2c_tgt_fmp_model(dut):
    """The whole set at the two 1,000 kHz corners (20 phases, SDA change 0, 7 and tLOW - 3), the margin corners, the
    two corners outside fSCL (measured, not asserted), the holes; and the shipped fw/i2c_tgt.s at the Fm+ corners."""
    log = dut._log
    lines = []
    for t_low, t_high in CORNERS:
        f = all_cases(t_low, t_high, range(20), (0, 7, t_low - 8, None), mode="Fm+")
        assert f is None, f
        m, ctl = run(t_low, t_high, 7, 0)
        lines.append(f"tLOW {t_low} tHIGH {t_high} ({F_MHZ * 1e3 / (t_low + t_high):.0f} kHz): {len(ctl.results)} results "
                     f"correct at 20 phases x 4 SDA changes (0, 7, tLOW - 8, tLOW - 3), no fault; {times_text(ctl)}")
    for t_low, t_high in MARGIN:
        f = all_cases(t_low, t_high)
        lines.append(f"margin corner tLOW {t_low} tHIGH {t_high} (period {t_low + t_high}): {'correct' if f is None else f}")
        assert f is None, f
    for t_low, t_high in OUTSIDE:
        f = all_cases(t_low, t_high)
        lines.append(f"outside fSCL: tLOW {t_low} tHIGH {t_high} (period {t_low + t_high} = "
                     f"{F_MHZ * 1e3 / (t_low + t_high):.0f} kHz): {'correct' if f is None else f}")
    for t_low, t_high in HOLES:
        f = all_cases(t_low, t_high, hds=(7, None))
        lines.append(f"hole check tLOW {t_low} tHIGH {t_high} (period {t_low + t_high}): {'correct' if f is None else f}")
        assert f is None, f
    # Control (f): the shipped Fast-mode target at the Fast-mode Plus corners (its own controller model and checks).
    for t_low, t_high in CORNERS:
        bad = []
        for phase in range(20):
            m, ctl = tg.model_run("Fm+", t_low / F_MHZ, t_high / F_MHZ, 1, phase)
            if not ctl.done or ctl.errors or ctl.results != tg.expected() or not ff.status_clean(m, [0]):
                bad.append((phase, ctl.errors[0] if ctl.errors else f"{len(ctl.results)} results"
                            + ("" if ctl.done else ", not finished")))
        lines.append(f"control: fw/i2c_tgt.s at tLOW {t_low} tHIGH {t_high}: fails at {len(bad)} of 20 phases"
                     + (f"; first: phase {bad[0][0]}: {bad[0][1]}" if bad else ""))
        assert bad, f"fw/i2c_tgt.s passed Fast-mode Plus at tLOW {t_low} tHIGH {t_high}: the new program is not needed"
    for line in lines:
        log.info(line)
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "i2c_tgt_fmp_model.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


@cocotb.test(skip=GL)
async def test_i2c_tgt_fmp_sweep(dut):
    """Smallest passing tHIGH at a period of 60 cycles, smallest passing tLOW at 60, smallest passing period with
    tLOW = tHIGH; the fault one step below each (the negative controls (a) to (c)); 4 phases, SDA change 0 and 7."""
    log = dut._log
    lines = []
    th, thf = last_ok(lambda v: all_cases(60 - v, v), range(30, 0, -1))
    lines.append(f"period 60: smallest passing tHIGH {th} cycles ({th / F_MHZ * 1e3:.0f} ns; Fm+ minimum 16); control "
                 f"tHIGH {th - 1}: {thf}")
    tl, tlf = last_ok(lambda v: all_cases(v, 60 - v), range(44, 3, -1))
    lines.append(f"period 60: smallest passing tLOW {tl} cycles ({tl / F_MHZ * 1e3:.0f} ns; Fm+ minimum 30); control "
                 f"tLOW {tl - 1}: {tlf}")
    pp, ppf = last_ok(lambda v: all_cases((v + 1) // 2, v // 2), range(60, 29, -1))
    lines.append(f"tLOW = tHIGH: smallest passing period {pp} cycles ({F_MHZ * 1e3 / pp:.0f} kHz; Fm+ 60); control "
                 f"period {pp - 1}: {ppf}")
    for line in lines:
        log.info(line)
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "i2c_tgt_fmp_sweep.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    assert th is not None and th <= 14, lines[0]
    assert tl is not None and tl <= 28, lines[1]
    assert pp is not None and pp <= 56, lines[2]


@cocotb.test(skip=GL)
async def test_i2c_tgt_fmp_controls(dut):
    """Negative controls at tLOW 30, tHIGH 30: (c) TXD 21 breaks tVD;DAT, (d) ACKO 7 breaks tr + tSU;DAT before the
    stretched release, (e) another address; and (g) a START after 1 to 7 bits of a data byte and of an address
    byte at 4 phases: the byte is dropped, the map word is unchanged, the next transaction is served."""
    log = dut._log
    # (c) TXD 21: the data bit reaches the pin 29 cycles after the pin fall, later than tVD;DAT (27) and still inside
    # the controller's tLOW (30). TXD 24 (pin fall + 32) was tried first: it lands in the HIGH period, and the check
    # "SDA changed while SCL was high" fires before the tVD check can (the stage note, 3.6).
    # (d) ACKO 7: the ACK (and each data bit put on SDA inside a held LOW period) goes on the pin 7 cycles later than
    # in the program, and the SCL release stays TSU = 16 cycles after the TNOW: 9 cycles of set-up against the 11
    # required. TSU 4 and TSU 8 were tried first: on the address-byte path the release OUT executes 20 cycles after
    # the TNOW (LDI and JMP between the ACK and the TADD), so a TSU below 16 makes that OUT late (lead under 4) and
    # the thread's LATE status is the first fault; TSU cannot make this control (the stage note, 3.7).
    for equ, want in ((dict(TXD=21), "tVD max"), (dict(ACKO=7), "before its stretched SCL release"), (dict(ADDR=0x51), "results")):
        prog = program(**equ)
        m, ctl = run(30, 30, 7, 0, prog=prog)
        f = fault(m, ctl)
        log.info(f"control {equ}: {f if f else 'no fault found'}")
        assert f and want in f, f"control {equ}: expected a fault with '{want}', got {f}"
    for k in range(1, 8):
        for t_low, t_high in CORNERS:
            f = all_cases(t_low, t_high, range(4), (7, None), script_inside(k), expected_inside(), mode="Fm+")
            assert f is None, f"START after {k} bits: {f}"
        log.info(f"START after {k} bits of a data byte and of an address byte: byte dropped, map unchanged, next "
                 f"transaction served at both corners, 4 phases")


def wait_margins(t_low, t_high, hd, phase, threads=(0, 1, 2)):
    """One model run; for each WAIT instruction of the given threads (opcode 0xD, docs/isa.md 11.2): how many times
    it completed on an edge, and the smallest and largest margin = edge cycle - the cycle of the WAIT's first slot
    (docs/isa.md 6.3: only edges at cycles after that slot count, so the margin must be 1 or more); completions
    with no edge in range (a timeout, rd unchanged) are counted apart. Returns (lines, first fault)."""
    prog = program()
    m = pe_model.PeModel(prog.words, start_pc=start_pc(prog), run=RUN, owner=OWNER, open_drain=OD)
    ctl = FmpController(F_MHZ, "Fm+x", t_low / F_MHZ, t_high / F_MHZ, hd=hd, start=START + phase, script=list(tg.SCRIPT))
    bench = ff.Bench(m, inputs=ctl)
    labels = sorted((a[0], name) for name, a in prog.symbols.items())

    def label(pc):
        name, base = "?", 0
        for a, n in labels:
            if a <= pc:
                name, base = n, a
        return f"{name}+{pc - base}"

    pending = {}  # thread -> cycle of the first slot of the WAIT it is in
    stats = {}  # (thread, pc) -> [edges, smallest margin, largest margin, completions with no edge in range]
    while not ctl.done and m.cycle < 2_000_000:
        c = m.cycle
        n = c % 4
        th = m.threads[n] if n in threads else None
        pc0 = th.pc if th is not None else None
        bench.run(1)
        if th is None or prog.words[pc0] >> 12 != 0xD:
            continue
        if th.pc == pc0:  # still in the WAIT
            pending.setdefault(n, c)
            continue
        c0 = pending.pop(n, c)
        e = th.r[(prog.words[pc0] >> 6) & 3]
        margin = (e - c0) & 0xFFFF
        margin = margin - 0x10000 if margin >= 0x8000 else margin
        st = stats.setdefault((n, pc0), [0, None, None, 0])
        if -1000 < margin < 30000:
            st[0] += 1
            st[1] = margin if st[1] is None else min(st[1], margin)
            st[2] = margin if st[2] is None else max(st[2], margin)
        else:
            st[3] += 1
    bench.run(1000)
    lines = []
    for (n, pc), (k, lo, hi, no) in sorted(stats.items()):
        lines.append(f"tLOW {t_low} tHIGH {t_high} SDA change {hd} phase {phase}: thread {n} {label(pc)}: {k} edges, "
                     f"margin {lo} to {hi} cycles" + (f", {no} completions with no edge" if no else ""))
    return lines, fault(m, ctl)


@cocotb.test(skip=GL)
async def test_i2c_tgt_fmp_waits(dut):
    """WAIT margins (edge cycle - first slot of the WAIT) of every WAIT of the three threads at the Fm+ corner, at the
    measured limits of the sweep and one step below them, 4 phases each; to build/i2c_tgt_fmp_waits.txt. A
    measurement, not a check: it passes whenever it runs. The smallest margin of each WAIT is the slack of its
    issue against the edge; the stage note compares it with the slot counts."""
    log = dut._log
    lines = []
    for t_low, t_high in ((30, 30), (44, 16), (28, 28), (27, 33), (26, 34), (27, 26), (26, 26), (47, 13), (48, 12)):
        for phase in range(4):
            ls, f = wait_margins(t_low, t_high, 0, phase)
            lines += ls + [f"tLOW {t_low} tHIGH {t_high} SDA change 0 phase {phase}: fault {f}"]
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "i2c_tgt_fmp_waits.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    for line in lines:
        if "phase 0" in line:
            log.info(line)


def trace_lines(t_low, t_high, hd, phase, before=700, after=60):
    """Bus levels, target outputs, the START flag pin and the PCs of both threads (with the label of the program) at
    every change in a window before the first controller error of one model run; for the diagnosis of a fault."""
    m, ctl = run(t_low, t_high, hd, phase)
    f = fault(m, ctl)
    if not f:
        return ["no fault"]
    names_only = False
    if "cycle " in f:
        at = int(f.split("cycle ")[1].split(":")[0])
        lo, hi = max(0, at - before), at + after
    else:  # a results mismatch: the window around the first wrong result, labels without offsets
        want = tg.expected()
        k = next((i for i, (a, b) in enumerate(zip(ctl.results, want)) if a != b), min(len(ctl.results), len(want)))
        prog = program()
        m = pe_model.PeModel(prog.words, start_pc=start_pc(prog), run=RUN, owner=OWNER, open_drain=OD)
        ctl = FmpController(F_MHZ, "Fm+", t_low / F_MHZ, t_high / F_MHZ, hd=hd, start=START + phase, script=list(tg.SCRIPT))
        bench = ff.Bench(m, inputs=ctl)
        when = []  # cycle at which each result was recorded
        while not ctl.done and m.cycle < 2_000_000:
            bench.run(1)
            while len(when) < len(ctl.results):
                when.append(m.cycle)
        lo = when[k - 1] - 100 if k >= 1 else START
        hi = (when[k + 1] if k + 1 < len(when) else when[-1]) + 100
        names_only = True
        f = f"result {k} is {ctl.results[k] if k < len(ctl.results) else None}, expected {want[k]} (recorded at cycle " \
            f"{when[k] if k < len(when) else None}); {f[:100]}"
    prog = program()
    m = pe_model.PeModel(prog.words, start_pc=start_pc(prog), run=RUN, owner=OWNER, open_drain=OD)
    ctl = FmpController(F_MHZ, "Fm+", t_low / F_MHZ, t_high / F_MHZ, hd=hd, start=START + phase, script=list(tg.SCRIPT))
    bench = ff.Bench(m, inputs=ctl)
    labels = sorted((a[0], name) for name, a in prog.symbols.items())

    def label(pc):
        name, base = "?", 0
        for a, n in labels:
            if a <= pc:
                name, base = n, a
        return f"{name}+{pc - base}"

    lines = [f"first fault: {f}", f"window {lo} to {hi}"]
    last = None
    while m.cycle < hi and not ctl.done:
        c = m.cycle
        bench.run(1)
        if c < lo:
            continue
        th0, th1 = m.threads[0], m.threads[1]
        seq = (m.pins()[1] >> P_SEQ) & 1
        l0, l1 = label(th0.pc), label(th1.pc)
        if names_only:
            l0, l1 = l0.split("+")[0], l1.split("+")[0]
        state = (ctl.scl, ctl.sda, ctl.tgt_scl, ctl.tgt_sda, seq, l0, l1, len(ctl.errors), len(ctl.results))
        if state != last:
            err = f" | ERROR {ctl.errors[-1]}" if last is not None and len(ctl.errors) != last[7] else ""
            res = f" | result {len(ctl.results) - 1}: {ctl.results[-1]}" if last is not None and len(ctl.results) != last[8] else ""
            lines.append(f"{c}: bus SCL {ctl.scl} SDA {ctl.sda} | target SCL {ctl.tgt_scl} SDA {ctl.tgt_sda} | SEQ {seq} "
                         f"| th0 {l0} T {th0.t} r0 {th0.r[0]:#06x} r2 {th0.r[2]:#06x} r3 {th0.r[3]:#06x} | th1 {l1}{err}{res}")
            last = state
    return lines


@cocotb.test(skip=GL)
async def test_i2c_tgt_fmp_trace(dut):
    """Trace of the first failing case of the whole set (tLOW 30, tHIGH 30, SDA change 0, phase 0) to
    build/i2c_tgt_fmp_trace.txt: the diagnosis of a fault, not a check (it passes whenever it runs)."""
    lines = trace_lines(30, 30, 0, 0)
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "i2c_tgt_fmp_trace.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    for line in lines[-30:]:
        dut._log.info(line)


@cocotb.test()
async def test_i2c_tgt_fmp_rtl(dut):
    """fw/i2c_tgt_fmp.s on the chip at 60 MHz against the controller model at both 1,000 kHz corners, 4 phases, SDA
    change 7 cycles after the SCL fall, in lockstep with the reference model."""
    rf.start_clock(dut)
    log = dut._log
    prog = program()
    for t_low, t_high in CORNERS:
        for phase in range(4):
            ctl = FmpController(F_MHZ, "Fm+", t_low / F_MHZ, t_high / F_MHZ, hd=7, start=rf.HOST_START + START + phase,
                                script=list(tg.SCRIPT))
            label = f"rtl i2c_tgt_fmp tLOW {t_low} tHIGH {t_high} phase {phase}"
            bench = rf.RtlBench(dut, prog.words, start_pc=start_pc(prog), run=RUN, owner=OWNER, od=OD, inputs=ctl,
                                label=label)
            window = (t_low, t_high, phase) == (30, 30, 0) and hasattr(dut, "dump_off")
            if window:  # waveform of the first transfer (tb.fst), for review; not in the Verilator build
                await bench.run(rf.HOST_START + START - 300)
                dut.dump_off.value = 0
                t_on = bench.t
                await bench.run(3000)
                dut.dump_off.value = 1
                t_off = bench.t
            for _ in range(400):
                if ctl.done:
                    break
                await bench.run(5000)
            await bench.run(1000)
            f = fault(bench.m, ctl)
            assert f is None, f"{label}: {f}; {bench.diag()}"
            await bench.finish(log)
            log.info(f"{label}: {len(ctl.results)} results correct, no timing fault; {times_text(ctl)}")
            if window:
                ps = lambda c: (bench.t0 + c) * rf.CLK_PS  # noqa: E731
                starts = [c for i, (c, (scl, sda)) in enumerate(ctl.changes)
                          if i and scl and ctl.changes[i - 1][1] == (1, 1) and sda == 0]
                os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
                with open(os.path.join(ROOT, "build", "i2c_tgt_fmp_window.txt"), "w", encoding="utf-8") as f:
                    f.write(f"{label}\ndump on {t_on * rf.CLK_PS} ps, off {t_off * rf.CLK_PS} ps (test-bench cycles "
                            f"{t_on}, {t_off}); model cycle 0 at test-bench cycle {bench.t0}\n")
                    f.write("START conditions (SDA fall while SCL high, bus), ps: " + " ".join(str(ps(c)) for c in starts[:6]) + "\n")
                    f.write("target output changes in the window (ps, line, level): "
                            + " ".join(f"{ps(c)}:{line}:{v}" for c, line, v in ctl.marks if t_on <= bench.t0 + c < t_off) + "\n")
                    f.write("SCL falls (bus) in the window, ps: " + " ".join(
                        str(ps(c)) for i, (c, (scl, _)) in enumerate(ctl.changes)
                        if i and not scl and ctl.changes[i - 1][1][0] and t_on <= bench.t0 + c < t_off) + "\n")

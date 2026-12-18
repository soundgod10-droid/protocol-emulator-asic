# SPDX-License-Identifier: Apache-2.0
"""I2C controllers with Fast-mode Plus timing that wait for the SCL rise at every bit (fw/i2c_ctl_fmps.s, one thread;
fw/i2c_ctl_fmp2.s, two threads), so a target that stretches the clock inside a byte is seen, in the reference model
and on the RTL at 60 MHz, checked against NXP UM10204 Rev. 7.0, Table 11, Fast-mode Plus column.

What it does:
  The bus and target model is test_fw_full.I2cBus (written from UM10204 3.1, not from the firmware) and
  test_i2c_fmp.BitStretchBus, whose target also holds SCL low from the SCL fall after a chosen bit of a chosen byte
  (bit-level clock stretching, UM10204 3.1.9). The script is the Fast-mode script (test_fw_full.i2c_script): write
  with ACK, repeated START, two reads (ACK, then NACK and STOP), an address without ACK and STOP. Every bus time is
  measured from the bus levels and compared with Table 11 (PDF page 44) as in test_i2c_fmp.check_fmp; the shortest
  SCL period must be the program's rated period.
  Model: the script without and with byte-level stretching (300 cycles) at 4 host phases; bit-level stretching after
  each of the 9 bits of a written byte and of a read byte, widths 1, 50, 300 and 3,000 cycles, target data delays 0,
  6 and 27 cycles (the tVD;DAT maximum), 4 phases, at the rated period and at the three periods above it.
  Sweeps: the SCL low time and the SCL high time of each program down to the first failure (a late event, a missed
  edge or a wrong result), which is the negative control one step below the limit; then the two limits together.
  Controls: the Table 11 check must reject a bus tLOW one cycle below 0.5 us; the shipped fw/i2c_ctl_fmp.s with
  bit-level stretching must fail the tHIGH check (the ground for the new programs).
  RTL: both programs on the chip in lockstep with the reference model, with byte-level and bit-level stretching; the
  same tests run on the gate-level netlist (gl_fw workflow).

Why:
  fw/i2c_ctl_fmp.s times bits 2 to 9 of a byte without waiting for the SCL rise, so it does not see a target that
  stretches inside a byte (its header). These programs wait at every bit; the cost in period is measured here.

Conditions: logic simulation at 60 MHz with ideal pins (no rise and fall times, no bus capacitance). The pads cannot
sink the 20 mA of Fast-mode Plus (docs/verification.md section 9), so an Fm+ bus needs a buffer between the chip pins
and the bus (docs/info.md, External hardware).
"""

import math
import os
import sys

import cocotb
from cocotb.utils import get_sim_time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "model"))
sys.path.insert(0, os.path.join(ROOT, "asm"))
sys.path.insert(0, os.path.join(ROOT, "test"))
import pe_asm  # noqa: E402
import pe_model  # noqa: E402
import test_fw_full as ff  # noqa: E402
import test_i2c_fmp as fm  # noqa: E402
import test_rtl_fw as rf  # noqa: E402

GL = os.environ.get("GATES") == "yes"
F_MHZ = 60
P_SCL, P_SDA = ff.P_SCL, ff.P_SDA
P_S, P_G = 0, 1  # uio[0], uio[1]: the strobe and the decision pin of fw/i2c_ctl_fmp2.s (thread 1 to thread 0)
VD_US = fm.VD_US
# The Table 11 Fm+ column without the minima of the controller's own clock (the sweeps go below them on purpose)
ff.I2C_LIMITS.setdefault("Fm+x", dict(fm.FMP, low=0.0, high=0.0, f_khz=1e9))

# program: the thread that gets the host words, the start label of each running thread, the pin owners, the rated
# period (cycles), and the names of the .equ values swept
PROGRAMS = {
    "i2c_ctl_fmps.s": dict(data=0, starts=("idle",), owner=ff.owners({P_SCL: 0, P_SDA: 0}), period=72,
                           low=("TLOW", 44), high=("THIGH", 20)),
    "i2c_ctl_fmp2.s": dict(data=1, starts=("clock", "data"), owner=ff.owners({P_SCL: 0, P_SDA: 1, P_S: 1, P_G: 1}),
                           period=60, low=("TLOW", 36), high=("THIGH", 16)),
}
OD = ff.open_drain({P_SCL, P_SDA})
STRETCH_BYTES = (1, 3)  # the written data byte and the first read byte of the script (byte numbers of I2cBus)
WIDTHS = (1, 50, 300, 3000)
TDS = (0, 6, 27)  # target data after the SCL fall: 27 cycles = the tVD;DAT maximum (0.45 us)


def assemble(name, **equ):
    return pe_asm.assemble(ff.source(name, **equ), name, 0)


def start_run(prog, info):
    pcs, run = [0] * pe_model.N_THREADS, [False] * pe_model.N_THREADS
    for n, label in enumerate(info["starts"]):
        pcs[n], run[n] = prog.symbols[label][0], True
    return tuple(pcs), tuple(run)


def model_run(name, words, bus=None, cycles=20_000, phase=0, **equ):
    """One model run of the program `name`: (bench, model, bus). phase: cycles before the first host word."""
    info = PROGRAMS[name]
    prog = assemble(name, **equ)
    pcs, run = start_run(prog, info)
    m = pe_model.PeModel(prog.words, start_pc=pcs, run=run, owner=info["owner"], open_drain=OD)
    bus = bus or ff.I2cBus(ff.I2C_ADDR, ff.I2C_READ)
    bench = ff.Bench(m, inputs=bus)
    bench.lates = []  # events issued with a lead outside 4 to 32,767 cycles: (cycle, lead, instruction)
    if hasattr(m, "_event_cycle"):
        orig = m._event_cycle

        def event_cycle(th, c, t):
            lead = (t - c) & 0xFFFF
            if not 4 <= lead <= ff.HORIZON:
                bench.lates.append((c, lead - 0x10000 if lead > ff.HORIZON else lead, prog.source[th.pc]))
            return orig(th, c, t)
        m._event_cycle = event_cycle
    bench.run(phase)
    bench.send(info["data"], *words)
    bench.run(cycles)
    return bench, m, bus


def check_times(changes, mode, label):
    """Table 11 minima of `mode` (test_fw_full.check_i2c_times) and the tVD;DAT / tVD;ACK maximum, as
    test_i2c_fmp.check_fmp. Returns the bus times; raises AssertionError with the fault."""
    ff.check_i2c_times(_Quiet(), changes, mode, F_MHZ, label)
    t = ff.i2c_times(changes)
    need = math.floor(VD_US * F_MHZ + 1e-9)
    regular = min(t["low"])
    vd, fall, inside, pending, data_bit = [], None, [], [], False
    prev = changes[0][1]
    for c, (scl, sda) in changes[1:]:
        if scl != prev[0]:
            if not scl:
                if data_bit:
                    vd += pending
                fall, inside, data_bit = c, [], False
            else:
                pending = inside if fall is not None and c - fall <= regular else []
                data_bit = True
        elif sda != prev[1]:
            if not scl and fall is not None:
                inside.append(c - fall)
            elif scl:
                data_bit = False
        prev = (scl, sda)
    assert vd and max(vd) <= need, f"{label}: SDA change {max(vd)} cycles after the SCL fall, tVD maximum {need} cycles"
    return t


class _Quiet:
    def info(self, *a, **k):
        pass


def fault(name, bench, m, bus, replies, events, mode="Fm+", period=None, label=""):
    """Text of the first fault of a run, or None: thread status, late events, replies, bus events, Table 11, period."""
    info = PROGRAMS[name]
    for n in range(len(info["starts"])):
        th = m.threads[n]
        if th.status or not th.run:
            return (f"thread {n} status {th.status} (bit 0 LATE, bit 1 ERR), run {th.run}, {th.stop_reason}; "
                    f"late events {bench.lates[:3]}")
    if bench.lates:
        return f"late events {bench.lates[:3]}"
    got = bench.words(info["data"])
    if got != replies:
        return f"replies {[hex(w) for w in got]}"
    if ff.i2c_events(bus) != events:
        return f"bus events {ff.i2c_events(bus)}"
    try:
        t = check_times(bus.changes, mode, label)
    except AssertionError as e:
        return str(e)
    if period is not None and min(t["period"]) != period:
        return f"shortest SCL period {min(t['period'])} cycles, want {period}"
    return None


def run_case(name, bus=None, phase=0, mode="Fm+", period=None, cycles=20_000, **equ):
    words, replies, events = ff.i2c_script()
    bench, m, bus = model_run(name, words, bus, cycles, phase, **equ)
    return fault(name, bench, m, bus, replies, events, mode, period, f"{name}"), bench, m, bus


def stretch_cases(name, period, widths=WIDTHS, tds=TDS, phases=range(4), bytes_=STRETCH_BYTES, **equ):
    """Bit-level stretching after each of the 9 bits of the chosen bytes. Returns (number of runs, first fault)."""
    n = 0
    for b in bytes_:
        for pos in range(1, 10):
            at = (b, pos) if pos < 9 else (b + 1, 0)  # the fall after the ACK bit: I2cBus counts it in the next byte
            for width in widths:
                for td in tds:
                    for phase in phases:
                        bus = fm.BitStretchBus(ff.I2C_ADDR, ff.I2C_READ, at=at, width=width, td=td)
                        f, bench, m, bus = run_case(name, bus, phase, "Fm+", period, 24_000 + width, **equ)
                        n += 1
                        if f:
                            return n, (f"{name}: stretch of {width} cycles after bit {pos} of byte {b}, target data "
                                       f"{td} cycles after the fall, phase {phase}: {f}")
    return n, None


def last_ok(fn, values):
    """Last value of `values` (in their order) before the first one with a fault, and that fault."""
    last = None
    for v in values:
        f = fn(v)
        if f:
            return last, f
        last = v
    return last, None


def all_phases(name, mode="Fm+x", period=None, bus_fn=None, **equ):
    for phase in range(4):
        bus = bus_fn() if bus_fn else None
        f, bench, m, bus = run_case(name, bus, phase, mode, period, **equ)
        if f:
            return f"phase {phase}: {f}"
    return None


@cocotb.test(skip=GL)
async def test_i2c_fmp2_words(dut):
    """Memory words of the two programs beside fw/i2c_ctl_fmp.s."""
    old = fm.assemble().size
    for name, info in PROGRAMS.items():
        prog = assemble(name)
        starts = ", ".join(f"thread {n} at {prog.symbols[lab][0]}" for n, lab in enumerate(info["starts"]))
        dut._log.info(f"fw/{name}: {prog.size} words ({starts}); fw/i2c_ctl_fmp.s: {old} words; memory "
                      f"{pe_model.PROG_WORDS}")
        assert prog.size <= pe_model.PROG_WORDS


@cocotb.test(skip=GL)
async def test_i2c_fmp2_model(dut):
    """Both programs in the reference model: the script without and with byte-level stretching at 4 phases, then
    bit-level stretching after every bit of a written and a read byte (4 widths, 3 target data delays, 4 phases) at
    the rated period and at the three periods above it; every bus time against Table 11 Fm+."""
    log = dut._log
    lines = []
    for name, info in PROGRAMS.items():
        period = info["period"]
        for stretch in (0, 300):
            for phase in range(4):
                bus = ff.I2cBus(ff.I2C_ADDR, ff.I2C_READ, stretch=stretch)
                f, bench, m, bus = run_case(name, bus, phase, "Fm+", period)
                assert f is None, f"{name}, byte-level stretch {stretch}, phase {phase}: {f}"
            t = ff.i2c_times(bus.changes)
            n_rated = sum(1 for p in t["period"] if p == period)
            lines.append(f"fw/{name}: byte-level stretch {stretch}: replies and bus events correct at 4 phases, no late "
                         f"event, Table 11 Fm+ met; {n_rated} SCL periods of {period} cycles ({F_MHZ * 1e3 / period:.0f} "
                         f"kHz), longest {max(t['period'])}; SCL low {min(t['low'])} to {max(t['low'])}, high "
                         f"{min(t['high'])} to {max(t['high'])} cycles; SDA after the fall {min(t['hd_dat'])} to "
                         f"{max(t['hd_dat'])}, set-up {min(t['su_dat'])} or more")
        n, f = stretch_cases(name, period)
        assert f is None, f
        lines.append(f"fw/{name}: bit-level stretching after each of the 9 bits of bytes {STRETCH_BYTES}, widths "
                     f"{WIDTHS}, target data {TDS} cycles after the fall, 4 phases: {n} runs correct at the rated "
                     f"period {period}")
        key, base = info["low"]
        for extra in (1, 2, 3):
            n, f = stretch_cases(name, period + extra, widths=(50,), tds=(6,), **{key: base + extra})
            assert f is None, f
            lines.append(f"fw/{name}: {key} {base + extra} (period {period + extra}): {n} bit-level stretch runs correct")
    for line in lines:
        log.info(line)
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "i2c_fmp2_model.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


@cocotb.test(skip=GL)
async def test_i2c_fmp2_sweep(dut):
    """Smallest passing SCL low time and SCL high time of each program (4 phases, no minima on the controller's own
    clock), the fault one step below each, and the two limits together; the controls: Table 11 rejects a bus tLOW of
    29 cycles, and fw/i2c_ctl_fmp.s fails the tHIGH check with bit-level stretching."""
    log = dut._log
    lines = []
    limits = {}
    for name, info in PROGRAMS.items():
        (klow, vlow), (khigh, vhigh) = info["low"], info["high"]
        lo, lof = last_ok(lambda v: all_phases(name, **{klow: v}), range(vlow, 3, -1))
        hi, hif = last_ok(lambda v: all_phases(name, **{khigh: v}), range(vhigh, 3, -1))
        both = all_phases(name, **{klow: lo, khigh: hi})
        f, bench, m, bus = run_case(name, None, 0, "Fm+x", None, **{klow: lo, khigh: hi})
        t = ff.i2c_times(bus.changes)
        limits[name] = (lo, hi, min(t["period"]), both)
        lines.append(f"fw/{name}: smallest passing {klow} {lo} (bus tLOW {min(t['low'])} cycles = "
                     f"{min(t['low']) / F_MHZ * 1e3:.0f} ns); control {klow} {lo - 1}: {lof}")
        lines.append(f"fw/{name}: smallest passing {khigh} {hi} (bus tHIGH {min(t['high'])} cycles = "
                     f"{min(t['high']) / F_MHZ * 1e3:.0f} ns); control {khigh} {hi - 1}: {hif}")
        lines.append(f"fw/{name}: {klow} {lo} with {khigh} {hi}: {'correct' if both is None else both}; shortest "
                     f"period {min(t['period'])} cycles ({F_MHZ * 1e3 / min(t['period']):.0f} kHz); rated {klow} "
                     f"{vlow}, {khigh} {vhigh}: period {info['period']} ({F_MHZ * 1e3 / info['period']:.0f} kHz)")
    # Control: the Table 11 check rejects a bus tLOW of 29 cycles (0.483 us) that the two-thread program itself runs.
    f = all_phases("i2c_ctl_fmp2.s", mode="Fm+", TLOW=29)
    lines.append(f"control: fw/i2c_ctl_fmp2.s with TLOW 29 against Table 11: {f}")
    assert f and "low" in f, f"control TLOW 29: wrong fault: {f}"
    # Control: the shipped fw/i2c_ctl_fmp.s with bit-level stretching fails the tHIGH check (its header says so).
    words, replies, events = ff.i2c_script()
    bench, m, bus = fm.model_run(words, bus=fm.BitStretchBus(ff.I2C_ADDR, ff.I2C_READ, at=(1, 3), width=50))
    try:
        check_times(bus.changes, "Fm+", "fw/i2c_ctl_fmp.s")
    except AssertionError as e:
        lines.append(f"control: fw/i2c_ctl_fmp.s with a stretch of 50 cycles after bit 3 of byte 1: {e}")
        assert "high" in str(e), f"fw/i2c_ctl_fmp.s with bit-level stretching: wrong fault: {e}"
    else:
        raise AssertionError("fw/i2c_ctl_fmp.s with bit-level stretching: Table 11 check found no fault")
    for line in lines:
        log.info(line)
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "i2c_fmp2_sweep.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    for name, info in PROGRAMS.items():
        lo, hi, period, both = limits[name]
        assert lo is not None and hi is not None and both is None, f"{name}: {limits[name]}"
        assert lo <= info["low"][1] - 2 or name == "i2c_ctl_fmps.s", f"{name}: no 2 cycles of margin on the low time"


async def rtl_case(dut, name, bus, label, window):
    """One RTL run of `name` with the bus model `bus` in lockstep with the reference model; returns the bus times."""
    info = PROGRAMS[name]
    prog = assemble(name)
    pcs, run = start_run(prog, info)
    words, replies, events = ff.i2c_script()
    bench = rf.RtlBench(dut, prog.words, start_pc=pcs, run=run, owner=info["owner"], od=OD, inputs=bus, label=label)
    bench.send(info["data"], *words)
    lines = []
    if window and hasattr(dut, "dump_off"):  # waveform of the first bytes (tb.fst), for review
        dut.dump_off.value = 0
        await bench.run(rf.HOST_START + 3200)
        dut.dump_off.value = 1
        now = get_sim_time(unit="ps")
        edges = [(c, scl) for i, (c, (scl, _)) in enumerate(bus.changes) if i and scl != bus.changes[i - 1][1][0]]
        lines.append(f"{label}: waveform from the start to {now} ps; SCL edges (ps, level) "
                     f"{[(round(now - (bench.m.cycle - c) * rf.CLK_PS), s) for c, s in edges[:24]]}")
    await bench.collect(info["data"], len(replies), limit=60_000)
    await bench.run(1000)
    await bench.finish(dut._log)
    got = bench.words(info["data"])
    assert got == replies, f"{label}: replies {[hex(w) for w in got]}"
    assert ff.i2c_events(bus) == events, f"{label}: bus events {ff.i2c_events(bus)}"
    t = check_times(bus.changes, "Fm+", label)
    assert min(t["period"]) == info["period"], f"{label}: shortest SCL period {min(t['period'])}, want {info['period']}"
    lines.append(f"{label}: {len(replies)} replies and {len(events)} bus events correct in lockstep; "
                 f"{sum(1 for p in t['period'] if p == info['period'])} SCL periods of {info['period']} cycles; SCL low "
                 f"{min(t['low'])} to {max(t['low'])}, high {min(t['high'])} to {max(t['high'])} cycles")
    return lines


@cocotb.test()
async def test_i2c_fmp2_rtl(dut):
    """fw/i2c_ctl_fmp2.s on the chip at 60 MHz in lockstep with the reference model: the script with 300 cycles of
    byte-level stretching, and with a stretch of 300 cycles after bit 3 of the address byte (bit level); Table 11."""
    rf.start_clock(dut)
    lines = await rtl_case(dut, "i2c_ctl_fmp2.s", ff.I2cBus(ff.I2C_ADDR, ff.I2C_READ, stretch=300),
                           "rtl i2c_ctl_fmp2 byte-level stretch 300", False)
    lines += await rtl_case(dut, "i2c_ctl_fmp2.s",
                            fm.BitStretchBus(ff.I2C_ADDR, ff.I2C_READ, at=(0, 3), width=300, stretch=300),
                            "rtl i2c_ctl_fmp2 bit-level stretch 300 after bit 3 of byte 0", True)
    for line in lines:
        dut._log.info(line)
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "i2c_fmp2_window.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


@cocotb.test()
async def test_i2c_fmps_rtl(dut):
    """fw/i2c_ctl_fmps.s on the chip at 60 MHz in lockstep with the reference model: the script with 300 cycles of
    byte-level stretching and a stretch of 300 cycles after bit 5 of the written data byte; Table 11."""
    rf.start_clock(dut)
    lines = await rtl_case(dut, "i2c_ctl_fmps.s",
                           fm.BitStretchBus(ff.I2C_ADDR, ff.I2C_READ, at=(1, 5), width=300, stretch=300),
                           "rtl i2c_ctl_fmps stretch 300 after bit 5 of byte 1 and after each byte", False)
    for line in lines:
        dut._log.info(line)

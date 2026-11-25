# SPDX-License-Identifier: Apache-2.0
"""CAN 2.0A node at 500 kbit/s: fw/can4.s (four threads) and fw/can3.s (three threads) against the independent CAN
node model of test_flex.py, in the reference model and on the RTL at 60 MHz, beside fw/can.s (two threads).

What it does:
  The node and bus models are test_flex.CanNode and test_flex.CanBus (written from the Bosch CAN Specification 2.0
  Part A), unchanged. A case runs the three parts of test_flex.can_case (the chip sends CAN_FRAMES to the node, the
  node sends NODE_FRAMES to the chip, one arbitration that the chip loses) with the node's clock at -0.5 %, 0 or
  +0.5 %, a transceiver loop delay of 0 or 11 cycles (183 ns at 60 MHz: the TCAN1042-Q1 loop delay maximum is
  175 ns) and 4 start phases. The sweep lowers the bit time BT from 240 cycles in steps of 4 at a sample point of
  55 % until a structure fails, and records the first fault (the negative control one step below). The claimed
  values get the whole set, plus an arbitration lost at each of the 11 identifier bits and the RTR bit, a node
  frame with a wrong CRC (no ACK, CRC word not 0), a sender that leaves out a stuff bit (no ACK), and the sample
  point swept from 50 % to 85 % at BT 120. The table is written to build/can2_sweep.txt as well as to the log.
  The RTL tests run fw/can4.s at BT 120 (500 kbit/s) and 114 and fw/can3.s at its rated bit time on the chip, in
  lockstep with the reference model; the same tests run on the gate-level netlist (gl_fw workflow).

Why:
  fw/can.s reaches 250 kbit/s (BT 240): its receiver thread must issue the next resynchronization WAIT before the
  next bus edge, so all the work after the sample point fits in BT - SP cycles. fw/can4.s spreads the receiver over
  three threads that hand the bits on through pins (docs/isa.md 5.1: a uio pin reads back its own value), so only
  the sampler is bound by that latency. This file measures what each split gives with the same chip and keeps the
  numbers of the ones that fall short.

Conditions: logic simulation at 60 MHz with ideal pins; the loop delay stands for the transceiver and the pad delays
(docs/verification.md section 9); the channel pins between the threads are not loaded.
"""

import bisect
import os
import sys
import time
from collections import deque

import cocotb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "model"))
sys.path.insert(0, os.path.join(ROOT, "asm"))
sys.path.insert(0, os.path.join(ROOT, "test"))
import pe_asm  # noqa: E402
import pe_model  # noqa: E402
import test_flex as fx  # noqa: E402
import test_fw_full as ff  # noqa: E402
import test_rtl_fw as rf  # noqa: E402

GL = os.environ.get("GATES") == "yes"
F_MHZ = 60
DELAY = 11  # transceiver loop delay in cycles: 183 ns at 60 MHz, above the 175 ns maximum of the TCAN1042-Q1
P_RAW, P_RAWS, P_BITS, P_BIT, P_LAST, P_TXING = 0, 1, 2, 3, 6, 7  # channel pins between the threads (fw/can4.s)
BT_STD = 120  # 500 kbit/s at 60 MHz
BT_MARGIN = 114  # 5 % under the standard bit time
SP_FRAC = 0.55


def _frame_with_stuff_bit_after_crc(ident, second):
    """A frame whose CRC sequence ends in 5 equal bits: a stuff bit follows the last CRC bit, before the CRC
    delimiter (Part A page 22: stuffing covers SOF to the CRC sequence), so the ACK slot is one bit later than
    after a CRC sequence without one. The arbitration winner 0x77D with data 0x44 is such a frame; the sweep found
    the receivers of fw/can4.s and fw/can3.s acknowledging it one bit early."""
    for b in range(256):
        f = dict(ident=ident, data=[b, second])
        if len(set(fx.can_bits(**f)[-5:])) == 1:
            return f
    raise AssertionError("no frame with 5 equal bits at the end of the CRC sequence")


NODE_FRAMES = fx.NODE_FRAMES + [_frame_with_stuff_bit_after_crc(0x2A5, 0x5A)]
CHIP_FRAMES = fx.CAN_FRAMES + [_frame_with_stuff_bit_after_crc(0x0F1, 0xA5)]

# name: (file, threads that run, owner map, the thread whose words carry the destuffed bits, the thread whose words
# carry the CRC word of each frame)
STRUCTURES = {
    "S0": ("can.s", 2, {fx.P_TXA: 0, fx.P_TXB: 1}, 1, 1),
    "S3": ("can3.s", 3, {fx.P_TXA: 0, fx.P_TXB: 2, P_RAW: 1, P_RAWS: 1}, 2, 2),
    "S4": ("can4.s", 4, {fx.P_TXA: 0, fx.P_TXB: 3, P_RAW: 1, P_RAWS: 1, P_BITS: 2, P_BIT: 2, P_LAST: 2, P_TXING: 0}, 2, 3),
}
WHAT = {
    "S0": "fw/can.s, 2 threads: transmitter; receiver with resynchronization, destuffing, CRC, words and ACK",
    "S3": "fw/can3.s, 3 threads: transmitter; sampler; receiver with destuffing, CRC, words and ACK",
    "S4": "fw/can4.s, 4 threads: transmitter; sampler; parser (destuffing, words, frame end); CRC and ACK",
}
START_LABELS = {"S0": ("rx",), "S3": ("rx1", "rx2"), "S4": ("rx1", "rx2", "rx3")}


def program(name, bt, sp):
    fname = STRUCTURES[name][0]
    prog = pe_asm.assemble(ff.source(fname, BT=bt, SP=sp), fname, 0)
    pcs = [0] + [prog.symbols[lab][0] for lab in START_LABELS[name]]
    pcs += [0] * (4 - len(pcs))
    n = STRUCTURES[name][1]
    return prog, tuple(pcs), tuple(i < n for i in range(4))


def node_for(bt, node_ppm, node_sp, frames, start):
    nbt = bt * (1 + node_ppm * 1e-6)
    return fx.CanNode(nbt, round(0.75 * nbt) if node_sp is None else node_sp, sjw=max(1, round(nbt / 10)),
                      frames=[dict(f) for f in frames], start=start)


def run(name, bt, sp, node_frames=(), node_ppm=0, node_sp=None, node_start=0, delay=DELAY, node=None):
    """Chip (the threads of the structure) and one model node (or the given node). Returns (bench, model, node)."""
    prog, pcs, go = program(name, bt, sp)
    m = pe_model.PeModel(prog.words, start_pc=pcs, run=go, owner=ff.owners(STRUCTURES[name][2]),
                         open_drain=fx.od((fx.P_TXA, fx.P_TXB)))
    if node is None:
        node = node_for(bt, node_ppm, node_sp, node_frames, node_start)
    return ff.Bench(m, inputs=fx.CanBus([node], delay)), m, node


def parse_bits(words):
    """Frames (destuffed bits) from the words of a thread that gives no CRC word (fw/can4.s thread 2)."""
    out, i = [], 0
    while i + 1 < len(words):
        bits = [(words[i] >> (11 - j)) & 1 for j in range(12)] + [(words[i + 1] >> (15 - j)) & 1 for j in range(16)]
        i += 2
        total = 19 + (0 if bits[12] else 8 * min(fx.bits_value(bits[15:19]), 8)) + 15
        while total - len(bits) >= 16 and i < len(words):
            bits += [(words[i] >> (15 - j)) & 1 for j in range(16)]
            i += 1
        if i >= len(words):
            raise IndexError("frame not complete")
        w = words[i]
        p = w.bit_length() - 1
        bits += [(w >> (p - 1 - j)) & 1 for j in range(p)]
        out.append(bits)
        i += 1
    return out


def frames_of(name, bench):
    """[(destuffed bits, CRC word)] that the host read for each frame on the bus."""
    _, _, _, t_bits, t_crc = STRUCTURES[name]
    if t_bits == t_crc:
        return fx.can_rx_parse(bench.words(t_bits))
    frames = parse_bits(bench.words(t_bits))
    crcs = bench.words(t_crc)
    return [(b, crcs[k] if k < len(crcs) else None) for k, b in enumerate(frames)]


def fault(name, bench, m, node, log=(), chip_frames=(), node_frames=(), expect_lost=0):
    """Text of the first fault, or None: no LATE, ERR or stop on any running thread; no node error; the words of
    the receiving threads give every frame on the bus as the node read it, with a matching CRC; each chip frame on
    the bus once and acknowledged; each node frame acknowledged (test_flex.can_fault for any structure)."""
    _, nthreads, _, t_bits, _ = STRUCTURES[name]
    for n in range(nthreads):
        th = m.threads[n]
        if th.status or not th.run:
            return f"chip thread {n} status {th.status}, run {th.run}, {th.stop_reason}"
    if node.errors:
        return f"node errors {node.errors[:3]}"
    try:
        rx = frames_of(name, bench)
    except IndexError:
        return f"the words of thread {t_bits} cannot be parsed: {[hex(w) for w in bench.words(t_bits)]}"
    if len(rx) != len(node.received):
        return (f"thread {t_bits} reported {len(rx)} frames, the node saw {len(node.received)}: chip "
                f"{[(hex(fx.can_decode(b)['ident']), fx.can_decode(b)['data'], crcw) for b, crcw in rx]}, node "
                f"{[(hex(r['ident']), r['data']) for r in node.received]}; words {[hex(w) for w in bench.words(t_bits)[:8]]}")
    for (bits, crcw), r in zip(rx, node.received):
        d = fx.can_decode(bits)
        want = dict((k, r[k]) for k in ("ident", "rtr", "dlc", "data"))
        if crcw != 0 or not r["crc_ok"] or d != want:
            return f"chip read {d} CRC word {crcw}, the node read {r}"
    seen = [dict((k, r[k]) for k in ("ident", "rtr", "dlc", "data")) for r in node.received]
    for i, f in enumerate(chip_frames):
        d = fx.can_decode(fx.can_bits(**f))
        if seen.count(d) != 1:
            return f"chip frame {d} on the bus {seen.count(d)} times"
        oks = [(s, ab) for j, s, ab in log if j == i and s != 0xFFFF]
        if len(oks) != 1 or oks[0][0] is None or (oks[0][0] >> oks[0][1]) & 1:
            return f"chip frame {d}: status words {[(hex(s) if s is not None else None) for j, s, _ in log if j == i]}"
    lost = sum(1 for _, s, _ in log if s == 0xFFFF)
    if lost != expect_lost:
        return f"chip lost {lost} times, expected {expect_lost}"
    for f in node_frames:
        if fx.can_decode(fx.can_bits(**f)) not in seen:
            return f"node frame {f} not on the bus"
    if node.results.count("ack") != len(node_frames) or node.pending:
        return f"node results {node.results}, {len(node.pending)} frames not sent"
    return None


def arb_frames(k):
    """Node frames (a warm-up frame, then the frame that wins) and the chip frame that loses the arbitration at
    identifier bit k (k = 0 is ID-10, the first bit on the bus) or at the RTR bit (k = 11): the chip sends recessive
    there, the node dominant, and the bits before are the same. The 7 most significant identifier bits are not all
    recessive (Part A page 11)."""
    if k == 11:
        chip = dict(ident=0x77F, data=[], rtr=True, dlc=2)
        win = dict(ident=0x77F, data=[0x44, 0x55])
    else:
        ident = 0x7BF if k == 3 else 0x77F  # bit 10 - k of the chip identifier must be 1
        chip = dict(ident=ident, data=[0x22, 0x33])
        win = dict(ident=ident & ~(1 << (10 - k)), data=[0x44])
    return [dict(ident=0x700, data=[0x11]), win], [chip]


def case(name, bt, sp, delay=DELAY, node_ppm=0, node_sp=None, offsets=(0,), parts=("tx", "rx", "arb"), arb_bits=()):
    """None if, at each start phase, the chip sends CAN_FRAMES (acknowledged by the node), receives and acknowledges
    NODE_FRAMES, loses one arbitration at the last identifier bit (takes the winner's frame, then sends its frame),
    and loses the arbitration at each bit in arb_bits; else the first fault."""
    kw = dict(delay=delay, node_ppm=node_ppm, node_sp=node_sp)
    for off in offsets:
        if "tx" in parts:
            bench, m, node = run(name, bt, sp, **kw)
            bench.run(400 + off)
            log = fx.can_send_all(bench, CHIP_FRAMES, bt)
            bench.run(int(20 * bt))
            f = fault(name, bench, m, node, log, CHIP_FRAMES)
            if f:
                return f"chip to node, phase {off}: {f}"
        if "rx" in parts:
            bench, m, node = run(name, bt, sp, node_frames=NODE_FRAMES, node_start=400 + off, **kw)
            bench.run(int(300 * bt))
            f = fault(name, bench, m, node, node_frames=NODE_FRAMES)
            if f:
                return f"node to chip, phase {off}: {f}"
        arbs = []
        if "arb" in parts:
            arbs.append(("last identifier bit", [dict(ident=0x700, data=[0x11]), dict(ident=0x3C1, data=[0x44])],
                         [dict(ident=0x3C2, data=[0x22, 0x33])]))
        for k in arb_bits:
            node_f, chip_f = arb_frames(k)
            arbs.append((f"identifier bit {k}" if k < 11 else "RTR bit", node_f, chip_f))
        for what, node_f, chip_f in arbs:
            bench, m, node = run(name, bt, sp, node_frames=node_f, node_start=400 + off, **kw)
            bench.run(400 + off + int(30 * bt))
            log = fx.can_send_all(bench, chip_f, bt)
            bench.run(int(20 * bt))
            f = fault(name, bench, m, node, log, chip_f, node_f, expect_lost=1)
            if f:
                return f"arbitration at the {what}, phase {off}: {f}"
    return None


def full_set(name, bt, sp, offsets=range(4), ppms=(0, 5000, -5000), delays=(0, DELAY), arb_bits=()):
    """The criterion set: every start phase, node clock error and loop delay; the first fault or None."""
    for ppm in ppms:
        for delay in delays:
            f = case(name, bt, sp, delay=delay, node_ppm=ppm, offsets=offsets, arb_bits=arb_bits)
            if f:
                return f"node {ppm / 1e4:+.1f} %, delay {delay}: {f}"
    return None


def reduced_set(name, bt, sp):
    return full_set(name, bt, sp, offsets=range(4), ppms=(0, 5000, -5000), delays=(DELAY,))


def sp_of(bt, frac=SP_FRAC):
    return round(frac * bt)


class FaultyNode(fx.CanNode):
    """A node whose first frame carries a fault that a receiver must detect: fault "crc" (a wrong CRC-15) or "stuff"
    (sent without stuff bits: a run of 6 or more equal bits, Part A page 22). It sends that frame `tries` times, gives
    it up after that many attempts without ACK, and then sends the correct frames. The fault flag is kept beside the
    frame (the frame dicts stay arguments of can_bits)."""

    def __init__(self, *a, tries=2, **kw):
        super().__init__(*a, **kw)
        self.flags = deque(f.pop("fault", None) for f in self.pending)
        self.tries, self.sent = tries, 0

    def _begin(self, start, send):
        super()._begin(start, send)
        if send and self.flags[0]:
            bits = fx.can_bits(**self.pending[0], bad_crc=self.flags[0] == "crc")
            self.stream = (bits if self.flags[0] == "stuff" else fx.can_stuff(bits)) + [1] * 13
            self.idx, self.cur = 0, self.stream[0]
            self.sent += 1

    def _bit(self, v):
        n = len(self.pending)
        super()._bit(v)
        if len(self.pending) < n:  # the base class took an acknowledged frame off the queue
            self.flags.popleft()

    def _next(self):
        was = self.state
        super()._next()
        if was != "idle" and self.state == "idle" and self.flags and self.flags[0]:
            # The node's own receiver view of a frame without stuff bits ends early (it removes "stuff" bits that
            # the transmitter did not insert), so the base class would start the next frame at once, with the
            # faulty frame cut off and no intermission: a real node waits for bus idle (Part A page 19). The next
            # frame starts 13 bit times later (11 recessive bits for the chip's idle detection, with margin).
            self.start = max(self.start, int(self.bitstart + 13 * self.bt))
        if self.state == "idle" and self.flags and self.flags[0] and self.sent >= self.tries and self.results and \
                self.results[-1] == "no ack":
            self.pending.popleft()
            self.flags.popleft()


def negative_controls(name, bt, sp, lines, log):
    """(b) wrong CRC, (c) stuff error: the chip must not acknowledge and must report a CRC word that is not 0 (b) or
    not report the frame as correct (c); the good frame after it must be received and acknowledged. Returns the
    number of controls that behaved as stated."""
    ok = 0
    good = dict(ident=0x3C1, data=[0xFF, 0x00, 0x0F])
    for what, node in (("wrong CRC", FaultyNode(bt, round(0.75 * bt), sjw=max(1, round(bt / 10)),
                                                frames=[dict(ident=0x001, data=[0x80, 0x01], fault="crc"), good],
                                                start=400)),
                       ("stuff error (no stuff bits in a frame with a run of 12 dominant bits)",
                        FaultyNode(bt, round(0.75 * bt), sjw=max(1, round(bt / 10)),
                                   frames=[dict(ident=0x000, data=[0x00, 0x00], fault="stuff"), good], start=400))):
        bench, m, nd = run(name, bt, sp, node=node)
        bench.run(int(700 * bt))
        try:
            rx = frames_of(name, bench)
        except IndexError:  # the words of a misread frame need not parse; the good frame after it must still be there
            rx = []
        status = [m.threads[n].status for n in range(STRUCTURES[name][1])]
        acks, noacks = nd.results.count("ack"), nd.results.count("no ack")
        good_seen = any(fx.can_decode(b) == fx.can_decode(fx.can_bits(**good)) and c == 0 for b, c in rx if len(b) >= 34)
        bad_crc_words = [c for b, c in rx if len(b) >= 34 and fx.can_decode(b) != fx.can_decode(fx.can_bits(**good))]
        passed = noacks >= 1 and acks == 1 and good_seen and all(s == 0 for s in status) and all(c != 0 for c in bad_crc_words)
        if what == "wrong CRC":
            passed = passed and len(bad_crc_words) >= 1
        # the good frame is acknowledged at its first attempt: the faulty frame left the receiver ready for the next SOF
        passed = passed and list(nd.results) == ["no ack"] * nd.tries + ["ack"]
        ok += passed
        line = (f"{name} BT {bt} SP {sp} control {what}: node results {nd.results}, node errors {nd.errors[:2]}; chip "
                f"frames {[(hex(fx.can_decode(b)['ident']) if len(b) >= 19 else '?', c) for b, c in rx]}; thread status "
                f"{status}: {'as stated' if passed else 'NOT as stated'}")
        lines.append(line)
        log.info(line)
    return ok


@cocotb.test(skip=GL)
async def test_can2_words(dut):
    """Memory words of the three programs; each fits the program memory with the data words."""
    for name in STRUCTURES:
        prog = program(name, BT_STD, sp_of(BT_STD))[0]
        dut._log.info(f"{name}: {WHAT[name]}: {prog.size} words")
        assert prog.size <= pe_model.PROG_WORDS


@cocotb.test(skip=GL)
async def test_can2_sweep(dut):
    """Smallest bit time of each structure at a 55 % sample point (steps of 4 from 240, the reduced set: 4 phases,
    node -0.5 / 0 / +0.5 %, loop delay 11) with the fault one step below; the whole criterion set at the claimed
    values (fw/can4.s BT 120 and 114 with the arbitration lost at each of the 12 arbitration bits; fw/can3.s at its
    smallest passing value + 8; fw/can.s at 240); holes from 114 to 240 for fw/can4.s (2 phases, +/-0.5 %, delay
    11); the sample point from 50 % to 85 % at BT 120 for fw/can4.s; the negative controls (wrong CRC, stuff error).
    fw/can4.s must pass 120 and 114 with the whole set."""
    log = dut._log
    lines = []

    def save():  # the table so far, so that a stopped run keeps its results
        os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
        with open(os.path.join(ROOT, "build", "can2_sweep.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    t_start = time.perf_counter()
    t0 = time.perf_counter()
    case("S4", BT_STD, sp_of(BT_STD), offsets=(0,))
    lines.append(f"one case (tx, rx, arb at one phase) of S4 at BT {BT_STD}: {time.perf_counter() - t0:.1f} s")
    log.info(lines[-1])
    smallest = {}
    for name in STRUCTURES:
        last, why = None, None
        for bt in range(240, 59, -4):
            sp = sp_of(bt)
            f = reduced_set(name, bt, sp)
            if f:
                why = f"BT {bt} (SP {sp}): {f[:220]}"
                break
            last = bt
        smallest[name] = last
        lines.append(f"{name} ({WHAT[name]}): smallest passing bit time {last} cycles = "
                     f"{F_MHZ * 1e3 / last if last else 0:.0f} kbit/s at 60 MHz, SP 55 %, reduced set; first failure {why}")
        log.info(lines[-1])
    lines.append(f"sweep done after {time.perf_counter() - t_start:.0f} s")
    save()
    # The whole set at the claimed values.
    claims = [("S0", 240), ("S4", BT_STD), ("S4", BT_MARGIN)]
    if smallest["S3"] is not None:
        claims.append(("S3", smallest["S3"] + 8))
    if smallest["S4"] is not None and smallest["S4"] < BT_MARGIN:
        claims.append(("S4", smallest["S4"]))  # information: the whole set at the smallest passing value
    full = {}
    for name, bt in claims:
        sp = sp_of(bt)
        f = full_set(name, bt, sp, arb_bits=range(12) if name == "S4" else ())
        full[(name, bt)] = f
        lines.append(f"{name} BT {bt} SP {sp} ({F_MHZ * 1e3 / bt:.0f} kbit/s): whole set (4 phases, node -0.5/0/+0.5 %, "
                     f"delay 0 and {DELAY}{', arbitration lost at each of the 12 arbitration bits' if name == 'S4' else ''}): "
                     f"{'correct' if f is None else 'FAULT ' + f[:220]}")
        log.info(lines[-1])
    save()
    holes = []
    for bt in range(BT_MARGIN, 241, 4):
        f = full_set("S4", bt, sp_of(bt), offsets=(0, 2), ppms=(5000, -5000), delays=(DELAY,))
        if f:
            holes.append((bt, f[:120]))
    lines.append(f"S4 bit times {BT_MARGIN} to 240 (2 phases, +/-0.5 %, delay {DELAY}): {'no hole' if not holes else holes}")
    log.info(lines[-1])
    save()
    sps = []
    for pct in range(50, 90, 5):
        sp = round(pct * BT_STD / 100)
        f = reduced_set("S4", BT_STD, sp)
        sps.append((pct, sp, "correct" if f is None else f[:160]))
    lines.append(f"S4 BT {BT_STD}, sample point sweep (reduced set): " + "; ".join(f"{p} % (SP {s}): {r}" for p, s, r in sps))
    log.info(lines[-1])
    save()
    n_ok = negative_controls("S4", BT_STD, sp_of(BT_STD), lines, log)
    lines.append(f"total {time.perf_counter() - t_start:.0f} s")
    save()
    assert full[("S4", BT_STD)] is None and full[("S4", BT_MARGIN)] is None, full
    assert not holes, holes
    assert n_ok == 2


def first_late(name, bt, sp, part, delay=DELAY, node_ppm=0, off=0):
    """Diagnostic: cycle, thread, address and source line of the first LATE or ERR in one part of a case."""
    prog, pcs, go = program(name, bt, sp)
    kw = dict(delay=delay, node_ppm=node_ppm)
    if part == "tx":
        bench, m, node = run(name, bt, sp, **kw)
        bench.run(400 + off)
        bench.send(0, *[w for fr in fx.CAN_FRAMES for w in fx.can_tx_words(fr)[0]])
    else:
        bench, m, node = run(name, bt, sp, node_frames=fx.NODE_FRAMES, node_start=400 + off, **kw)
    n = STRUCTURES[name][1]
    for _ in range(int(800 * bt)):
        bench.run(1)
        for t in range(n):
            th = m.threads[t]
            if th.status:
                return (f"{name} BT {bt} SP {sp} {part} delay {delay} phase {off}: cycle {m.cycle}: thread {t} status "
                        f"{th.status} at address {th.pc}: {prog.source[th.pc][1].strip()}")
    return f"{name} BT {bt} SP {sp} {part} delay {delay} phase {off}: no status change in 800 bit times"


def paths(name, bt, sp, part, delay=DELAY, node_ppm=0, off=0):
    """Diagnostic on the model: for each thread the smallest lead of a pin event (OUT or SAMPLE, with its source
    line) and the most one-slot instructions between two WAIT issues (LD, ST, LDX, STX count 2; with the source
    line of the WAIT), over one part of a case. Thread 0 keeps no WAIT path (its frame is between two WAITs)."""
    prog, pcs, go = program(name, bt, sp)
    kw = dict(delay=delay, node_ppm=node_ppm)
    if part == "tx":
        bench, m, node = run(name, bt, sp, **kw)
        bench.run(400 + off)
        bench.send(0, *[w for fr in fx.CAN_FRAMES for w in fx.can_tx_words(fr)[0]])
    else:
        bench, m, node = run(name, bt, sp, node_frames=fx.NODE_FRAMES, node_start=400 + off, **kw)
    n = STRUCTURES[name][1]
    lead, count, longest = {}, [0] * 4, {}
    ev0, ex0 = m._event_cycle, m._execute

    def ev(th, c, t):  # the smallest lead of each event instruction (thread, address)
        d = (t - c) & 0xFFFF
        d = d - 0x10000 if d & 0x8000 else d
        key = (th.number, th.pc)
        if key not in lead or d < lead[key][0]:
            lead[key] = (d, prog.source[th.pc][1].split(";")[0].strip())
        return ev0(th, c, t)

    def smallest_leads(k, how_many=3):
        items = sorted((d, src) for (t, _), (d, src) in lead.items() if t == k)
        return ", ".join(f"{d} at '{src}'" for d, src in items[:how_many])

    def ex(th, w, c, s):
        k, op = th.number, w >> 12
        if op == 0xD:
            if k not in longest or count[k] > longest[k][0]:
                longest[k] = (count[k], prog.source[th.pc][1].strip())
            count[k] = 0
        else:
            count[k] += 2 if op == 0xB or (op == 0 and (w >> 8) & 0xF in (3, 4)) else 1
        return ex0(th, w, c, s)

    m._event_cycle, m._execute = ev, ex
    bench.run(int(300 * bt))
    return (f"{name} BT {bt} SP {sp} {part} delay {delay} node {node_ppm / 1e4:+.1f} % phase {off}: smallest event leads "
            + "; ".join(f"thread {k}: {smallest_leads(k)}" for k in range(n))
            + " | most instructions between two WAITs "
            + "; ".join(f"thread {k}: {c} before '{src.split(';')[0].strip()}'" for k, (c, src) in sorted(longest.items()) if k > 0)
            + f" | status {[m.threads[t].status for t in range(n)]}")


@cocotb.test(skip=GL)
async def test_can2_paths(dut):
    """Diagnostic on the model: the smallest event lead of each thread (the ACK OUT of thread 3 is the tightest one
    at small bit times) and the longest WAIT-to-WAIT instruction path of threads 1 to 3, for fw/can4.s at BT 120,
    114 and 108 and fw/can3.s at its rated bit time, chip to node (+0.5 %) and node to chip (-0.5 %); written to
    build/can2_paths.txt."""
    lines = []
    for name, bt in (("S4", BT_STD), ("S4", BT_MARGIN), ("S4", 108), ("S3", BT_RATED_S3)):
        for part, ppm in (("tx", 5000), ("rx", -5000)):
            lines.append(paths(name, bt, sp_of(bt), part, node_ppm=ppm))
            dut._log.info(lines[-1])
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "can2_paths.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def trace(name, bt, sp, node, chip_frames=(), lead_cycles=0, tail_cycles=0, delay=DELAY, windows=()):
    """Diagnostic: the node's events (frame start, result, error) and the changes of the bus, the TXA and TXB pins
    and the channel pins with their cycles, for one scenario; then the events inside a window around each node frame
    start (-3 to +2 bit times) and each node error (-3 to +1 bit times)."""
    bench, m, nd = run(name, bt, sp, node=node, delay=delay)
    labels = {fx.P_TXA: "TXA", fx.P_TXB: "TXB", P_RAWS: "RAWS", P_BITS: "BITS", P_LAST: "LAST", P_TXING: "TXING"}
    for p, lab in labels.items():
        bench.watch(lab, lambda uo, uio, oe, p=p: fx.level(uio, oe, p))
    events = []
    see0 = nd.see

    def see(c, bus):
        n_err, n_res, st = len(nd.errors), len(nd.results), nd.state
        see0(c, bus)
        if len(nd.errors) > n_err:
            events.append((c, f"node error '{nd.errors[-1]}' bitstart {nd.bitstart:.1f} bits {len(nd.dbits)} tail {nd.tail}"))
        if len(nd.results) > n_res:
            events.append((c, f"node result {nd.results[-1]}"))
        if st == "idle" and nd.state != "idle":
            events.append((c, f"node frame begins (bitstart {nd.bitstart:.1f}, sending {nd.sending})"))
        elif st != "idle" and nd.state == "idle":
            events.append((c, "node idle"))
    nd.see = see
    bench.run(lead_cycles)
    log = fx.can_send_all(bench, chip_frames, bt) if chip_frames else []
    bench.run(tail_cycles)
    changes = [(c, f"{lab} {v}") for lab in labels.values() for c, v in bench.changes(lab)]
    bus = [(c, f"bus {v}") for c, v in bench.inputs.changes]
    allev = sorted(events + changes + bus)
    starts = [c for c, e in events if e.startswith("node frame begins")] + [c for c, e in changes if e == "TXING 1"]
    errs = [c for c, e in events if e.startswith("node error")]
    windows = list(windows) + [(c - 3 * bt, c + 2 * bt) for c in starts] + [(c - 3 * bt, c + bt) for c in errs]
    n = STRUCTURES[name][1]
    out = [f"{name} BT {bt} SP {sp} delay {delay}: chip log {log}; node results {nd.results}; node errors {nd.errors}; "
           f"thread status {[m.threads[t].status for t in range(n)]}; PCs {[m.threads[t].pc for t in range(n)]}; "
           f"words of thread {STRUCTURES[name][3]} {[hex(w) for w in bench.words(STRUCTURES[name][3])]}; "
           f"CRC words {[hex(w) for w in bench.words(STRUCTURES[name][4])]}"]
    out += [f"  {c}: {e}" for c, e in events]
    for lo, hi in windows:
        out.append(f"  window {lo} to {hi}:")
        out += [f"    {c}: {e}" for c, e in allev if lo <= c <= hi]
    return "\n".join(out)


@cocotb.test(skip=GL)
async def test_can2_trace(dut):
    """Diagnostic traces of the two cases that the sweep of fw/can4.s reports below BT 120: at BT 114 the arbitration
    lost at identifier bit 10 with loop delay 0 (the chip lost twice), and at BT 108 the arbitration lost at
    identifier bit 5 with loop delay 11 (the node saw a bit error at bit 42, tail 8); written to build/can2_trace.txt."""
    lines = []
    for bt, k, delay in ((BT_MARGIN, 10, 0), (108, 5, DELAY)):
        sp = sp_of(bt)
        node_f, chip_f = arb_frames(k)
        lines.append(trace("S4", bt, sp, node_for(bt, 0, None, node_f, 400), chip_frames=chip_f,
                           lead_cycles=400 + 30 * bt, tail_cycles=20 * bt, delay=delay, windows=((bt * 85, bt * 117),)))
    for line in lines:
        dut._log.info(line[:2000])
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "can2_trace.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


@cocotb.test(skip=GL)
async def test_can2_whole_std(dut):
    """The whole criterion set of fw/can4.s at BT 120 alone (the sweep runs it too), for a quick check."""
    f = full_set("S4", BT_STD, sp_of(BT_STD), arb_bits=range(12))
    dut._log.info(f"S4 BT {BT_STD} whole set: {'correct' if f is None else f}")
    assert f is None, f


@cocotb.test(skip=GL)
async def test_can2_controls(dut):
    """The two negative controls of fw/can4.s at BT 120 alone (the sweep runs them too), for a quick check."""
    lines = []
    n_ok = negative_controls("S4", BT_STD, sp_of(BT_STD), lines, dut._log)
    assert n_ok == 2, lines


@cocotb.test(skip=GL)
async def test_can2_first_late(dut):
    """Diagnostic: the first LATE or ERR (thread, address, source line) of each structure at the bit times where the
    sweep failed; written to build/can2_late.txt."""
    lines = [first_late("S4", 240, sp_of(240), "tx"), first_late("S3", 240, sp_of(240), "tx"),
             first_late("S4", BT_STD, sp_of(BT_STD), "tx", delay=0), first_late("S4", BT_STD, sp_of(BT_STD), "rx", delay=0),
             first_late("S4", 160, sp_of(160), "tx"), first_late("S0", 184, sp_of(184), "rx", off=1)]
    for line in lines:
        dut._log.info(line)
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "can2_late.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def idle_sof(name, bt, sp, runs, e, e0=800):
    """Thread 0 with a frame to send, and RX driven by the test instead of a bus: recessive, a fall at e0, then an
    edge at the end of each run of `runs` bit times (every edge after the first is e cycles late against the bit
    grid of the first: another device's clock error or transceiver delay), then recessive for good, as after an
    EOF. Returns (cycle of the first TXA fall after the last edge or None, cycle of the last edge, thread 0 status).
    The transmitter must start its frame 11 bit times after the last edge (Part A page 19: intermission after the
    EOF; the trace in the stage record shows exactly 11 BT at the pin)."""
    prog, pcs, go = program(name, bt, sp)
    m = pe_model.PeModel(prog.words, start_pc=pcs, run=go, owner=ff.owners(STRUCTURES[name][2]),
                         open_drain=fx.od((fx.P_TXA, fx.P_TXB)))
    edges, t = [e0], e0
    for r in runs:
        t += r * bt
        edges.append(t + e)

    def rx(c, uo, uio, oe):
        return (1 - (bisect.bisect_right(edges, c) & 1)) << fx.UI_CRX, 0

    bench = ff.Bench(m, inputs=rx)
    bench.watch("txa", lambda uo, uio, oe: fx.level(uio, oe, fx.P_TXA))
    bench.send(0, *fx.can_tx_words(dict(ident=0x555, data=[0x11]))[0])
    bench.run(edges[-1] + 13 * bt)
    falls = [c for c, v in bench.changes("txa") if v == 0 and c > e0]
    return (falls[0] if falls else None), edges[-1], m.threads[0].status


@cocotb.test(skip=GL)
async def test_can2_idle(dut):
    """The transmitter's bus-idle detection of each program against edge patterns: runs of 1 to 5 bit times (two
    runs, then a last run of 1 or 5) with the later edges 0 to BT - 1 cycles (steps of 3) late against the first
    edge's bit grid. The SOF must come 11 bit times after the last edge: earlier is a false idle (the chip would
    transmit inside another node's frame), later than 1 cycle is recorded too. Table in build/can2_idle.txt."""
    log = dut._log
    lines, faults = [], 0
    for name, bt in (("S4", BT_STD), ("S4", BT_MARGIN), ("S3", BT_RATED_S3), ("S0", 240)):
        sp = sp_of(bt)
        early, late, total, examples, per_pattern = 0, 0, 0, [], {}
        for r1 in range(1, 6):
            for r2 in range(1, 6):
                for r3 in (1, 5):
                    for e in range(0, bt, 3):
                        sof, last, status = idle_sof(name, bt, sp, (r1, r2, r3), e)
                        total += 1
                        want = last + 11 * bt
                        if sof is None or status:
                            d = f"no SOF, status {status}"
                        elif sof < want - 1:
                            early += 1
                            per_pattern[(r1, r2, r3)] = per_pattern.get((r1, r2, r3), 0) + 1
                            d = f"SOF {(want - sof) / bt:.2f} bit times early ({sof - 800 - e} cycles after the first fall)"
                        elif sof > want + 1:
                            late += 1
                            d = f"SOF {sof - want} cycles late"
                        else:
                            continue
                        if len(examples) < 8:
                            examples.append(f"runs {(r1, r2, r3)}, e {e}: {d}")
        faults += early + late
        lines.append(f"{name} BT {bt}: {total} patterns, {early} false idles (SOF before 11 bit times after the last edge), "
                     f"{late} late; patterns with false idles (runs: count) "
                     f"{sorted(per_pattern.items(), key=lambda kv: -kv[1])[:12]}; examples {examples}")
        log.info(lines[-1])
    os.makedirs(os.path.join(ROOT, "build"), exist_ok=True)
    with open(os.path.join(ROOT, "build", "can2_idle.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    assert faults == 0, lines


# ----- RTL -----


async def rtl_case(dut, name, bt, sp, parts=("tx", "rx", "arb"), arb_bits=()):
    """The parts of a case on the chip at 60 MHz, node +0.5 % (tx, arb) or -0.5 % (rx), loop delay 11, in lockstep
    with the reference model."""
    log = dut._log
    prog, pcs, go = program(name, bt, sp)
    kw = dict(start_pc=pcs, run=go, owner=ff.owners(STRUCTURES[name][2]), od=fx.od((fx.P_TXA, fx.P_TXB)))

    def bench_for(node, label):
        return rf.RtlBench(dut, prog.words, inputs=fx.CanBus([node], DELAY), label=label, **kw)

    rate = F_MHZ * 1e3 / bt
    if "tx" in parts:
        label = f"rtl {name} {rate:.0f} kbit/s BT {bt} SP {sp}, chip to node +0.5 %, delay {DELAY}"
        node = node_for(bt, 5000, None, (), 0)
        bench = bench_for(node, label)
        await bench.run(rf.HOST_START)
        sent = await rf.can_send_all(bench, CHIP_FRAMES, bt)
        await bench.run(int(20 * bt))
        await bench.collect(STRUCTURES[name][4], len(CHIP_FRAMES))
        f = fault(name, bench, bench.m, node, sent, CHIP_FRAMES)
        assert f is None, f"{label}: {f}; {bench.diag()}"
        await bench.finish(log)
        log.info(f"{label}: correct")
    if "rx" in parts:
        label = f"rtl {name} {rate:.0f} kbit/s BT {bt} SP {sp}, node -0.5 % to chip, delay {DELAY}"
        node = node_for(bt, -5000, None, NODE_FRAMES, rf.HOST_START)
        bench = bench_for(node, label)
        await bench.run(rf.HOST_START + int(300 * bt))
        await bench.collect(STRUCTURES[name][4], len(NODE_FRAMES))
        f = fault(name, bench, bench.m, node, node_frames=NODE_FRAMES)
        assert f is None, f"{label}: {f}; {bench.diag()}"
        await bench.finish(log)
        log.info(f"{label}: correct")
    arbs = []
    if "arb" in parts:
        arbs.append(("last identifier bit", [dict(ident=0x700, data=[0x11]), dict(ident=0x3C1, data=[0x44])],
                     [dict(ident=0x3C2, data=[0x22, 0x33])]))
    for k in arb_bits:
        node_f, chip_f = arb_frames(k)
        arbs.append((f"identifier bit {k}" if k < 11 else "RTR bit", node_f, chip_f))
    for what, node_f, chip_f in arbs:
        label = f"rtl {name} {rate:.0f} kbit/s BT {bt} SP {sp}, arbitration lost at the {what}, node +0.5 %, delay {DELAY}"
        node = node_for(bt, 5000, None, node_f, rf.HOST_START)
        bench = bench_for(node, label)
        await bench.run(rf.HOST_START + int(30 * bt))
        sent = await rf.can_send_all(bench, chip_f, bt)
        await bench.run(int(20 * bt))
        await bench.collect(STRUCTURES[name][4], len(node_f) + len(chip_f))
        f = fault(name, bench, bench.m, node, sent, chip_f, node_f, expect_lost=1)
        assert f is None, f"{label}: {f}; {bench.diag()}"
        await bench.finish(log)
        log.info(f"{label}: correct")


@cocotb.test()
async def test_can4_rtl(dut):
    """fw/can4.s (4 threads) on the chip at 500 kbit/s (BT 120, SP 55 %): the three parts, and the arbitration lost
    at identifier bit 0 and at the RTR bit."""
    rf.start_clock(dut)
    await rtl_case(dut, "S4", BT_STD, sp_of(BT_STD), arb_bits=(0, 11))


@cocotb.test(skip=GL)
async def test_can4_rtl_margin(dut):
    """fw/can4.s on the chip at BT 114 (526 kbit/s, 5 % under the standard bit time): the three parts."""
    rf.start_clock(dut)
    await rtl_case(dut, "S4", BT_MARGIN, sp_of(BT_MARGIN))


BT_RATED_S3 = 180  # rated bit time of fw/can3.s: the smallest passing value of the sweep (172) + 8 (build/can2_sweep.txt)


@cocotb.test()
async def test_can3_rtl(dut):
    """fw/can3.s (3 threads) on the chip at its rated bit time: the three parts."""
    rf.start_clock(dut)
    await rtl_case(dut, "S3", BT_RATED_S3, sp_of(BT_RATED_S3))

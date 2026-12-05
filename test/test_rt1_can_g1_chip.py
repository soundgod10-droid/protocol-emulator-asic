"""fw/can_g1.s, the CAN 2.0A node on the general serial line unit, in the whole chip (research test, branch rt1-g1).

The host port loads the program and the unit's 26 configuration words (the table at CFGT of the firmware header),
gives the TXA pin (uio0: helper drive, helper select 0, signal 0) and starts thread 0; the frames go in and out through
PUSH and PULL as the firmware header says, with the FIFO rule of docs/host_port.md 9. The bus is the wired AND of the
TXA pin (a released pin counts as recessive: the transceiver's TXD pull-up) and the CAN node model of test/can_node.py
(written from the Bosch CAN Specification 2.0 Part A, not from the RTL or the firmware); the unit's RXD input is
ui_in[0] (the table's SEL word names input 8, docs/isa.md 5.1) and gets the bus `delay` cycles after the TXA pin, as a transceiver loop does. The
chip's pin flip-flop is in that loop, so delay 13 here is the 14-cycle loop of test_rt1_can_g1 at the unit. Pass or
fail is decided from the chip pins, the host words and the node model only, so the tests run at gate level too.
"""

import datetime
import os
import re
import sys

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge
from cocotb.utils import get_sim_time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (os.path.join(ROOT, "asm"), os.path.join(ROOT, "fw")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import host_spi as hs  # noqa: E402
import pe_asm  # noqa: E402
from can_node import Node, frame_bits, of_bits, stream_of, to_bits  # noqa: E402
from test_rt1_can_g1 import BT, CAN_CFG, CHIP_FRAMES, HWLEN_CFG, MODE_RX, MODE_RXOFF, NODE_FRAMES, Stamped  # noqa: E402
from test_rt1_outside import NOPIN, pack_words  # noqa: E402

FW = os.path.join(ROOT, "fw", "can_g1.s")
OUT = os.path.join(HERE, "output")
CLK_PS = 16666                                  # 60 MHz
PIN_TXA = 1 << 4                                # docs/host_port.md 4: helper drive, helper select 0, signal 0 = TXA
RXD = 0                                         # ui_in bit of the RXD line
RXD_IN = 8                                      # its input number for the SEL word: inputs 0 to 7 are the uio pins, 8 to
                                                # 12 are ui_in[0] to ui_in[4] (docs/isa.md 5.1); input 0 would be the TXA
                                                # pin itself, which reads back its own value (the first run of this test)
F_TXLATE, F_CRCA, F_STUFF, F_RXOVER = 1 << 1, 1 << 6, 1 << 8, 1 << 9   # STATUS flags in the (2, f) word
R_ACK, R_NACK, R_LOST, R_BITERR = 0, 1, 2, 3    # the (3, r) word of the firmware header
IDLE = 11 * BT                                  # recessive cycles before a node joins the bus (Part A page 19: bus idle)
DELAY = 13                                      # TXA pin to RXD pin, cycles (the unit sees 14 with its pin flip-flop)
NAMES = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def equ(name):
    """Value of a .equ of the firmware (the host must know CFGT to write the table)."""
    with open(FW, encoding="utf-8") as f:
        m = re.search(r"^\s*\.equ\s+" + name + r"\s*,\s*(\d+)", f.read(), re.M)
    assert m, f"fw/can_g1.s: no .equ {name}"
    return int(m.group(1))


def cfg_table():
    """The 26 words of the firmware's table: index 0 MODE with the receiver off, 1 to 24 of the CAN configuration with
    the end of frame by the DLC field (test_rt1_can_g1 CAN_CFG and HWLEN_CFG), then MODE with the receiver on."""
    cfg = dict(CAN_CFG)
    cfg.update(HWLEN_CFG)
    cfg[8] = RXD_IN | NOPIN                        # SEL: DIN from ui_in[0], no AUX inputs
    assert sorted(cfg) == list(range(25)), sorted(cfg)
    return [MODE_RXOFF] + [cfg[i] for i in range(1, 25)] + [MODE_RX]


def expected_bits(f):
    """What the chip must report for a frame of the node: the destuffed bits after the SOF, then the 15 CRC bits."""
    _, meta = stream_of(f)
    return meta["bits"][1:] + to_bits(meta["crc"], 15)


def bits_of(words):
    """The line bits of the chip's words: the first bit in bit 0 of the first word (docs/helpers.md 2)."""
    return [(w >> i) & 1 for w in words for i in range(16)]


class Log:
    """Each line goes to the simulator log and to test/output/rt1_can_g1_chip.txt (appended, a header with the test
    name and the wall clock in UTC per test), because the run log is cut when it is long."""

    PATH = os.path.join(OUT, "rt1_can_g1_chip.txt")

    def __init__(self, log, name):
        self.log = log
        os.makedirs(OUT, exist_ok=True)
        with open(self.PATH, "a", encoding="utf-8") as f:
            f.write(f"== {name} at {datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}\n")

    def info(self, text):
        self.log.info(text)
        with open(self.PATH, "a", encoding="utf-8") as f:
            f.write(text + "\n")


class ChipBus:
    """Wired-AND bus of the chip's TXA pin and the model nodes, run at each falling clock edge; the bus level reaches
    the RXD pin `delay` cycles later. Records the bus changes and the TXA pin changes (cycle, level, ps)."""

    def __init__(self, dut, spi, delay):
        self.dut, self.spi = dut, spi
        self.nodes = []
        self.c, self.started = 0, None
        self.txa = 1
        self.set_delay(delay)
        self.changes = [(0, 1)]
        self.txa_changes = []
        self.idle = 0
        self.stop = False
        self.task = cocotb.start_soon(self.run())

    def set_delay(self, delay):
        self.delay = delay
        self.hist = [1] * (delay + 1)

    def pin(self):
        v, oe = self.dut.uio_out.value, self.dut.uio_oe.value
        if not (v.is_resolvable and oe.is_resolvable) or not (oe.to_unsigned() & 1):
            return 1                                   # released or unknown: the transceiver's TXD pull-up
        return v.to_unsigned() & 1

    async def run(self):
        fe = FallingEdge(self.dut.clk)
        while not self.stop:
            await fe
            txa = self.pin()
            if txa != self.txa:
                self.txa = txa
                self.txa_changes.append((self.c, txa, get_sim_time("ps")))
            bus = txa
            for n in self.nodes:
                bus &= n.level(self.c)
            for n in self.nodes:
                n.see(self.c, bus)
            if bus != self.changes[-1][1]:
                self.changes.append((self.c, bus))
            self.idle = self.idle + 1 if bus else 0
            self.hist.append(bus)
            del self.hist[0]
            self.spi.inputs = (self.spi.inputs & ~(1 << RXD)) | (self.hist[0] << RXD)
            self.spi._drive()
            self.c += 1


class Host:
    """The host of fw/can_g1.s: it pulls the thread's words (pairs tag, value: 1 a received word, 2 the flags at the
    end of that frame, 3 the result of the own frame) and pushes a frame as the header says, 4 - count words per PUSH
    (docs/host_port.md 9)."""

    def __init__(self, spi, bus):
        self.spi, self.bus = spi, bus
        self.words, self.cur = [], []
        self.rx_frames, self.results, self.odd = [], [], []

    def take(self, ws):
        self.words.extend(ws)
        while len(self.words) >= 2:
            tag, val = self.words[0], self.words[1]
            del self.words[:2]
            if tag == 1:
                self.cur.append(val)
            elif tag == 2:
                self.rx_frames.append((self.cur, val, self.bus.c))
                self.cur = []
            elif tag == 3:
                self.results.append((val, self.bus.c))
            else:
                self.odd.append((tag, val))

    async def poll(self):
        ws, _ = await self.spi.pull(0)
        self.take(ws)

    async def send(self, f):
        bits = frame_bits(f)[0]
        wds, last = pack_words(bits)
        todo = [(len(wds) << 8) | (last % 16)] + wds
        while todo:
            st = await self.spi.read_status(4)
            free = 4 - st["in_cnt"][0]
            if free > 0:
                await self.spi.push(0, todo[:free])
                todo = todo[free:]
            await self.poll()

    async def until(self, done, limit):
        """Polls the thread's words until done() or bus cycle `limit`; returns done()."""
        while not done() and self.bus.c < limit:
            await self.poll()
        return done()


class Trace:
    """RTL-only view for the diagnosis of a failure (nothing at gate level, where the netlist has no RTL names):
    thread 0's PC in each of its slots, the cycles in which the unit's RXEOP flag rises, with the bus cycle."""

    def __init__(self, dut, bus, prog):
        self.dut, self.bus, self.prog = dut, bus, prog
        self.pcs, self.eops = [], []
        try:
            self.core = dut.user_project.u_proc.u_core
            self.unit = dut.user_project.u_proc.u_usb
            self.task = cocotb.start_soon(self.run())
        except AttributeError:
            self.core = None

    async def run(self):
        fe = FallingEdge(self.dut.clk)
        prev = 0
        while not self.bus.stop:
            await fe
            now = int(self.core.now.value)
            if now & 3 == 0:
                st = self.core.st0.value.to_unsigned()
                self.pcs.append((self.bus.c, (st >> 80) & 0x1FF))
            s = int(self.unit.sticky.value)
            if (s >> 5) & 1 and not (prev >> 5) & 1:
                self.eops.append((self.bus.c, now))
            prev = s

    def line(self, pc):
        ln, text = self.prog.source.get(pc, (0, ""))
        return f"{pc}:{ln}:{text.strip()[:28]}"

    def report(self, since=0, window=320, last=40):
        """Lines: for each of the first 8 RXEOP rises from bus cycle `since` on, the bus changes and the PCs
        (compressed) in the window after it; the last PCs."""
        if self.core is None:
            return ["no RTL state at gate level"]
        out = []
        for c0, now in [e for e in self.eops if e[0] >= since][:8]:
            ch = [(c - c0, v) for c, v in self.bus.changes if c0 - 120 <= c <= c0 + window]
            pcs = [(c - c0, pc) for c, pc in self.pcs if c0 <= c <= c0 + window]
            comp = []
            for d, pc in pcs:
                if not comp or comp[-1][1] != pc:
                    comp.append((d, pc))
            out.append(f"RXEOP at bus cycle {c0} (now {now}): bus changes (cycles after it, level) {ch}; PCs after it "
                       f"{[(d, self.line(pc)) for d, pc in comp[:60]]}")
        tail = []
        for c, pc in self.pcs[-last:]:
            if not tail or tail[-1][1] != pc:
                tail.append((c, pc))
        out.append(f"last PCs of thread 0 (bus cycle, pc:line:text) {[(c, self.line(pc)) for c, pc in tail]}")
        return out


async def chip_start(dut, log, delay):
    """Chip reset, program and configuration table through the host port, the TXA pin, START."""
    prog = pe_asm.assemble_file(FW)
    cfgt, fbuf = equ("CFGT"), equ("FBUF")
    assert prog.size <= 512 and fbuf >= 512 and cfgt >= fbuf + 8, (prog.size, fbuf, cfgt)
    table = cfg_table()
    if hasattr(dut, "dump_off"):
        dut.dump_off.value = 1                         # the arbitration test opens a window
    cocotb.start_soon(Clock(dut.clk, CLK_PS, unit="ps").start())
    dut.ena.value = 1
    dut.ui_in.value = (1 << hs.CS_N_BIT) | (1 << RXD)
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)
    spi = hs.SpiTimed(dut)
    spi.inputs = 1 << RXD                              # RXD recessive before the bus runs
    spi._drive()
    await spi.write_mem(0, prog.image()[:prog.size])
    await spi.write_mem(cfgt, table)
    head, _ = hs.config_words((0, 0, 0, 0), (True, False, False, False), [None] * 15, [False] * 15)
    pins = [0] * 15
    pins[0] = PIN_TXA
    await spi.write_cfg(0, head)
    await spi.write_cfg(16, pins)
    bus = ChipBus(dut, spi, delay)
    await spi.start()
    bus.started = bus.c
    log.info(f"fw/can_g1.s: {prog.size} program words, table of {len(table)} words at {cfgt}, TXA on uio0, RXD on "
             f"ui_in[{RXD}], pin loop {delay} cycles; START at bus cycle {bus.started}")
    return spi, bus, prog


async def join(bus, node):
    """Puts a node on the bus once the bus has been recessive for 11 bit times. Returns the TXA pin changes since START
    as (cycles after START, level)."""
    fe = FallingEdge(bus.dut.clk)
    while bus.idle < IDLE:
        await fe
    node.results = Stamped(bus)
    bus.nodes.append(node)
    return [(c - bus.started, lv) for c, lv, _ in bus.txa_changes if c >= bus.started]


async def exchange(host, bus, node, chip_frames, node_frames, per_frame=1200 * BT):
    """The chip sends chip_frames one at a time (the host gives the next after the result of the previous one, a
    frame that lost the arbitration is sent again by the firmware); then the node gets node_frames and sends them.
    Returns a fault text when a result or the node's frames do not come in time, else None."""
    r0, f0, a0 = len(host.results), len(host.rx_frames), node.results.count("ack")
    for i, f in enumerate(chip_frames):
        await host.send(f)
        ok = await host.until(lambda: sum(1 for r, _ in host.results[r0:] if r != R_LOST) > i, bus.c + per_frame)
        if not ok:
            return f"no result for chip frame {hex(f['ident'])} in {per_frame} cycles; results {host.results[r0:]}"
    node.pending.extend(dict(f) for f in node_frames)
    ok = await host.until(lambda: len(host.rx_frames) >= f0 + len(node_frames) and not node.pending
                          and node.results.count("ack") >= a0 + len(node_frames),
                          bus.c + per_frame * max(1, len(node_frames)))
    await host.until(lambda: False, bus.c + 40 * BT)   # the last words
    if not ok:
        return (f"node frames not through: frames reported {[(len(w), hex(fl)) for w, fl, _ in host.rx_frames[f0:]]}, "
                f"node results {list(node.results)}, {len(node.pending)} pending")
    return None


def fault(host, node, chip_frames, node_frames, r0=0, f0=0, expect_lost=None):
    """Text of the first fault, or None. expect_lost None: any number of legitimate arbitration losses."""
    if node.errors:
        return f"node errors {node.errors[:3]}"
    for f in chip_frames:
        b = frame_bits(f)[0]
        n = sum(1 for r in node.received if r["bits"] == b)
        if n != 1:
            return f"chip frame {hex(f['ident'])}: on the bus {n} times (node view)"
    bad = [hex(r["ident"]) for r in node.received if not r["crc_ok"]]
    if bad:
        return f"node read frames with a bad CRC: {bad}"
    res = [r for r, _ in host.results[r0:]]
    if [r for r in res if r != R_LOST] != [R_ACK] * len(chip_frames):
        return f"chip results {res} for {len(chip_frames)} frames (0 ack, 1 no ack, 2 arbitration lost, 3 bit error)"
    if expect_lost is not None and res.count(R_LOST) != expect_lost:
        return f"arbitration lost {res.count(R_LOST)} times, expected {expect_lost}: {res}"
    got = host.rx_frames[f0:]
    flagged = [hex(fl) for _, fl, _ in got if fl & (F_STUFF | F_RXOVER | F_TXLATE)]
    if flagged:
        return f"frame flags with STUFFERR, RXOVER or TXLATE: {flagged}"
    for f in node_frames:
        exp = expected_bits(f)
        n = sum(1 for w, fl, _ in got if fl & F_CRCA and bits_of(w)[:len(exp)] == exp)
        if n != 1:
            return (f"node frame {hex(f['ident'])}: reported {n} times with the CRC correct; reports "
                    f"{[(hex(of_bits(bits_of(w)[:11])), len(w), hex(fl)) for w, fl, _ in got]}")
    if len(got) != len(node_frames):
        return f"{len(got)} frames reported for {len(node_frames)} node frames"
    if node.results.count("ack") != len(node_frames) or node.pending:
        return f"node results {list(node.results)}, {len(node.pending)} frames pending"
    if host.odd:
        return f"host words with an unknown tag: {host.odd[:4]}"
    return None


def describe(host, node, r0=0, f0=0):
    return (f"chip results {[r for r, _ in host.results[r0:]]}; frames reported (words, flags) "
            f"{[(len(w), hex(fl)) for w, fl, _ in host.rx_frames[f0:]]}; node results {list(node.results)}; node "
            f"received {[hex(r['ident']) for r in node.received]}")


def timeline(host, bus, node, n=40):
    """The bus edges, the chip's results and the node's results in bit times from the first SOF after START."""
    t0 = next((c for c, v in bus.changes if v == 0 and c > bus.started), bus.started)
    edges = [(round((c - t0) / BT, 2), v) for c, v in bus.changes if c > bus.started][:n]
    res = [(round((c - t0) / BT, 2), r) for r, c in host.results]
    nr = [(round((c - t0) / BT, 2), r) for r, c in zip(list(node.results), node.results.stamps)]
    return f"bus {edges}; chip results {res}; node {nr}"


async def status_clean(spi, log):
    st = await spi.read_status()
    log.info(f"host status: running {st['running']}, run {st['run']}, late {st['late']}, err {st['err']}, "
             f"cmd_err {st['cmd_err']}, push_drop {st['push_drop']}")
    assert st["running"] and st["run"][0] and not st["err"][0] and not st["late"][0], st
    assert not st["cmd_err"] and not st["push_drop"], st


@cocotb.test()
async def test_rt1_can_g1_chip_1m(dut):
    """fw/can_g1.s at 1 Mbit/s in the chip: the chip sends CHIP_FRAMES (DLC 0 to 8, a remote frame, runs that need
    stuffing), each acknowledged by the node (the firmware reads the ACK slot and reports 0); then the node sends
    NODE_FRAMES (DLC 0, 2, 3, 7) and the chip reports each with the CRC correct and acknowledges it; node at +0.5 %
    with a 13-cycle pin loop, then at -0.5 % with 9 cycles, on the same running chip. Thread 0 ends running with no
    LATE or ERR, the port with no PUSH_DROP or CMD_ERR."""
    log = Log(dut._log, "test_rt1_can_g1_chip_1m")
    spi, bus, prog = await chip_start(dut, log, DELAY)
    host = Host(spi, bus)
    tr = Trace(dut, bus, prog)
    lines = []
    for ppm, delay in ((5000, 13), (-5000, 9)):
        bus.set_delay(delay)
        btn = BT * (1 + ppm * 1e-6)
        node = Node(btn, round(0.8 * btn), name=f"node{ppm:+d}")
        c_start = bus.c
        start = await join(bus, node)
        r0, f0 = len(host.results), len(host.rx_frames)
        err = await exchange(host, bus, node, CHIP_FRAMES, NODE_FRAMES)
        f = err or fault(host, node, CHIP_FRAMES, NODE_FRAMES, r0, f0, expect_lost=0)
        bus.nodes.remove(node)
        lines.append(f"1 Mbit/s node {ppm:+d} ppm, pin loop {delay} cycles: {'PASS' if f is None else 'FAIL: ' + f}; "
                     f"{describe(host, node, r0, f0)}; TXA pin changes since START {start}")
        log.info(lines[-1])
        if f is not None:
            log.info(timeline(host, bus, node))
            for line in tr.report(c_start):
                log.info(line)
        assert f is None, lines[-1]
    await status_clean(spi, log)
    bus.stop = True


async def window(dut, bus, node, marks, length=1100):
    """Waveform window for the check on screen (D45): the dump goes on at the chip's SOF that follows the node's first
    acknowledged frame (the node's second frame joins it: the arbitration) and off `length` cycles later."""
    fe = FallingEdge(dut.clk)
    seen = 0
    while not bus.stop:
        await fe
        if "on" not in marks:
            while seen < len(bus.txa_changes):
                c, lv, ps = bus.txa_changes[seen]
                seen += 1
                if lv == 0 and len(node.pending) == 1 and node.results.count("ack") == 1:
                    dut.dump_off.value = 0
                    marks["on"], marks["on_ps"], marks["sof"], marks["sof_ps"] = bus.c, get_sim_time("ps"), c, ps
                    break
        elif "off" not in marks and bus.c >= marks["on"] + length:
            dut.dump_off.value = 1
            marks["off"], marks["off_ps"] = bus.c, get_sim_time("ps")


@cocotb.test()
async def test_rt1_can_g1_chip_arb(dut):
    """Arbitration in the chip: the node has two frames (0x100, then 0x3C1) from the moment it joins the bus; the host
    gives the chip 0x7F0 at the same time. The chip receives the node's first frame and acknowledges it, starts its
    frame in the intermission (the node's second frame joins the SOF), loses at identifier bit 10 (the chip's TXA pin
    goes recessive 60 cycles after its SOF and does not fall again before the ACK of the winner), reports 2
    (arbitration lost), receives the winner, sends its frame after it and reports 0. Writes
    test/output/rt1_can_g1_chip_wave.gtkw (markers: A the chip's SOF on TXA, B the SOF on RXD, C the chip's recessive
    identifier bit 10, E the dump end)."""
    log = Log(dut._log, "test_rt1_can_g1_chip_arb")
    spi, bus, _ = await chip_start(dut, log, DELAY)
    host = Host(spi, bus)
    cf = [dict(ident=0x7F0, data=[0x22, 0x33])]
    nf = [dict(ident=0x100, data=[0x11]), dict(ident=0x3C1, data=[0x44])]
    node = Node(BT, 48, frames=[dict(f) for f in nf], name="node")
    marks = {}
    if hasattr(dut, "dump_off"):
        cocotb.start_soon(window(dut, bus, node, marks))
    start = await join(bus, node)
    err = await exchange(host, bus, node, cf, [])
    f = err or fault(host, node, cf, nf, expect_lost=1)
    # the pin view of the lost arbitration: the SOF of the chip's frame that the node's second frame joined
    sof = marks.get("sof")
    if sof is None:
        sof = next((c for c, lv, _ in bus.txa_changes if lv == 0 and node.results.stamps and c > node.results.stamps[0]), None)
    after = [(c - sof, lv) for c, lv, _ in bus.txa_changes if sof is not None and c > sof][:3]
    lines = [f"arbitration (node 0x100 then 0x3C1 against the chip's 0x7F0): {'PASS' if f is None else 'FAIL: ' + f}; "
             f"{describe(host, node)}; TXA pin changes since START {start}; TXA after the chip's SOF {after}"]
    log.info(lines[-1])
    if f is not None:
        log.info(timeline(host, bus, node))
    if "on" in marks:
        a, b, c3 = marks["sof_ps"], marks["sof_ps"] + DELAY * CLK_PS, marks["sof_ps"] + BT * CLK_PS
        mk = {"A": a, "B": b, "C": c3, "E": marks.get("off_ps", a)}
        gtkw = os.path.join(OUT, "rt1_can_g1_chip_wave.gtkw")
        with open(gtkw, "w", encoding="utf-8") as fh:
            fh.write(f'[dumpfile] "{os.path.join(HERE, "tb.fst")}"\n[timestart] {int(marks["on_ps"])}\n[size] 1600 900\n'
                     f'[signals_width] 330\n')
            fh.write(f"*-22.5 {int(b)} {' '.join(str(int(mk[n])) if n in mk else '-1' for n in NAMES)}\n")
            for sig in ("tb.clk", "(7)tb.uio_oe[7:0]", "(7)tb.uio_out[7:0]", "(7)tb.ui_in[7:0]", "tb.host_cs_n",
                        "tb.host_miso"):
                fh.write(sig + "\n")
        log.info(f"wave window: dump on at bus cycle {marks['on']} ({marks['on_ps']} ps), off at {marks.get('off')}; "
                 f"chip SOF on TXA at cycle {sof} = {int(a)} ps, on RXD {int(b)} ps, identifier bit 10 {int(c3)} ps; save "
                 f"file {gtkw}")
    assert f is None, lines[-1]
    assert len(after) >= 3 and after[0] == (BT, 1) and after[1][0] > 30 * BT, f"TXA after the chip's SOF: {after}"
    await status_clean(spi, log)
    bus.stop = True


@cocotb.test()
async def test_rt1_can_g1_chip_bad_crc(dut):
    """Control: the node's frame with a corrupted CRC: every report of the chip has CRCA_OK 0, the chip sends no ACK
    (the node sees no ack and repeats the frame); three repeats are collected. Thread 0 keeps running."""
    log = Log(dut._log, "test_rt1_can_g1_chip_bad_crc")
    spi, bus, _ = await chip_start(dut, log, DELAY)
    host = Host(spi, bus)
    node = Node(BT, 48, frames=[dict(NODE_FRAMES[0])], bad_crc=True, name="node")
    await join(bus, node)
    ok = await host.until(lambda: len(host.rx_frames) >= 3, bus.c + 3 * 400 * BT)
    reports = [(len(w), hex(fl)) for w, fl, _ in host.rx_frames]
    log.info(f"control, corrupted CRC: frames reported (words, flags) {reports}; node results {list(node.results)}; "
             f"chip results {[r for r, _ in host.results]}")
    assert ok and not any(fl & F_CRCA for _, fl, _ in host.rx_frames), reports
    assert "no ack" in node.results and "ack" not in node.results, list(node.results)
    await status_clean(spi, log)
    bus.stop = True


@cocotb.test()
async def test_rt1_can_g1_chip_rate(dut):
    """Control: the node at 800 kbit/s (75 cycles a bit) against the chip at 1 Mbit/s: no report with the CRC correct
    and the frame's bits; the node gets no ack. Thread 0 keeps running."""
    log = Log(dut._log, "test_rt1_can_g1_chip_rate")
    spi, bus, _ = await chip_start(dut, log, DELAY)
    host = Host(spi, bus)
    node = Node(75.0, 60, frames=[dict(NODE_FRAMES[0])], name="node")
    await join(bus, node)
    await host.until(lambda: False, bus.c + 3 * 400 * BT)
    exp = expected_bits(NODE_FRAMES[0])
    good = [hex(fl) for w, fl, _ in host.rx_frames if fl & F_CRCA and bits_of(w)[:len(exp)] == exp]
    log.info(f"control, node at 800 kbit/s: frames reported (words, flags) {[(len(w), hex(fl)) for w, fl, _ in host.rx_frames]}; "
             f"correct {len(good)}; node results {list(node.results)}; node errors {node.errors[:2]}")
    assert not good, good
    assert "ack" not in node.results, list(node.results)
    await status_clean(spi, log)
    bus.stop = True


LOOPS = (2, 5, 9, 13, 17, 21, 25, 29, 33, 37, 41, 45, 49, 53)   # pin loops of the sweep, cycles: 33 ns to 883 ns


@cocotb.test()
async def test_rt1_can_g1_chip_loop(dut):
    """Pin-loop sweep for the condition of the rate claim: on one running chip, with the node at +0.5 %, each pin
    loop of LOOPS (TXA pin to RXD pin, cycles) in turn: the chip sends CHIP_FRAMES[1:3] (DLC 0 and DLC 1) and the
    node NODE_FRAMES[:2], every frame acknowledged and reported as in _1m. The sweep stops at the first loop that
    fails (the firmware's state after a failure is not a fresh one), so the result is the largest loop of an unbroken
    run of passes from the smallest. The first run (loops 2 to 29) passed every loop, against a prediction of a limit
    near 22 cycles from the ACK read: that prediction was wrong because the unit's end-of-frame flag comes from the
    own frame as received, so it moves with the loop and the ACK read (105 to 108 cycles after it, fw/can_g1.s
    header) stays at the ACK bit's decision point for every loop; here the node answers with no delay of its own,
    so the ACK bit is on the RXD pin from 57 + loop cycles after the flag and the read sees it while loop <= 48.
    Prediction for the extended sweep: the first failure between 37 and 49 cycles (the receiver's resynchronisation
    window of 12 before the decision point 48 gives 36 as the lower bound, the ACK read 48 as the upper). In a real
    bus the other node's loop and twice the cable delay add to the pin loop in that budget (design note 5.1). The
    loops of _1m (9 and 13) must pass; the others are measured and logged."""
    log = Log(dut._log, "test_rt1_can_g1_chip_loop")
    spi, bus, prog = await chip_start(dut, log, LOOPS[0])
    host = Host(spi, bus)
    tr = Trace(dut, bus, prog)
    cf, nf = CHIP_FRAMES[1:3], NODE_FRAMES[:2]
    results = []
    for delay in LOOPS:
        bus.set_delay(delay)
        btn = BT * 1.005
        node = Node(btn, round(0.8 * btn), name=f"node{delay}")
        c_start = bus.c
        await join(bus, node)
        r0, f0 = len(host.results), len(host.rx_frames)
        err = await exchange(host, bus, node, cf, nf)
        f = err or fault(host, node, cf, nf, r0, f0, expect_lost=0)
        bus.nodes.remove(node)
        results.append((delay, f))
        log.info(f"pin loop {delay} cycles ({delay * CLK_PS / 1000:.0f} ns): {'PASS' if f is None else 'FAIL: ' + f}; "
                 f"{describe(host, node, r0, f0)}")
        if f is not None:
            log.info(timeline(host, bus, node))
            for line in tr.report(c_start):
                log.info(line)
            break
    st = await spi.read_status()
    passed = [d for d, f in results if f is None]
    first_fail = next(((d, f) for d, f in results if f is not None), None)
    log.info(f"pin-loop sweep: passed {passed} cycles; first failure {first_fail}; host status running "
             f"{st['running']}, late {st['late']}, err {st['err']}, cmd_err {st['cmd_err']}, push_drop {st['push_drop']}")
    bus.stop = True
    assert all(d in passed for d in (9, 13)), results

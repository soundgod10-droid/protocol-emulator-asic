; fw/i2c_tgt_fmp.s - I2C target with Fast-mode Plus timing (SCL up to 1 MHz at 60 MHz) on three threads: the same
; 7-bit address, 256-byte register map, write, random read and current-address read as fw/i2c_tgt.s, with the
; START condition taken from an SDA edge instead of a poll loop.
;
; What it does:
;   Pins: SCL = uio[6], SDA = uio[7] (open drain, external pull-ups; thread 0). SEQ = uio[5]: a push-pull output
;   of thread 1 that thread 0 reads back through port PINS (a uio pin with OE = 1 reads its own value, docs/isa.md
;   5.1); thread 1 toggles it at each START condition.
;   Thread 1 (label det) waits for each SDA fall and reads SCL in its next slot, 5 to 8 cycles after the filtered
;   edge (SCL as it was 5 to 8 cycles after the SDA fall at the pin). SCL low: a data change after an SCL fall
;   (tHD;DAT 0 to tLOW - 9 cycles), nothing. SCL high: a START condition (SDA fell while SCL was high, UM10204
;   3.1.4), or a data change 3 to 8 cycles before an SCL rise (tSU;DAT is 50 ns = 3 cycles; the target's own 0
;   bits in a read are 6 cycles before the release at tLOW 30). The two differ in the SCL level before the SDA
;   fall, which no thread can read after the fall (a thread reads a pin 5 to 8 cycles after its WAIT completed at
;   the earliest). Thread 2 (label rec) gives it: it waits for each SCL rise and stores the edge cycle in data
;   word RT, 12 to 15 cycles after the rise edge. Thread 1 reads RT 21 to 24 cycles after the SDA edge (after
;   that store for a rise 3 to 8 cycles after the SDA fall; isa 3.3 leaves a read 1 to 4 cycles after a store
;   undefined) and subtracts the SDA edge cycle: 3 to 8 means a data change, nothing; negative means the last
;   rise was before the fall, SCL high on both sides: a START. SEQ toggles, on the pins 49 to 52 cycles after the
;   SDA fall; thread 0 reads it at the first SCL rise after the START, 46 cycles or more after the fall (tHD;STA +
;   tLOW), 12 to 15 cycles after that rise. While SCL does not rise for 4,000 cycles, thread 2 stores a time
;   20,000 to 24,000 cycles in the past, so the difference of a START on a long idle bus stays negative (no 16-bit
;   wrap). STOP conditions are not reported: a START always comes before the next clock pulse. (The first version
;   read SCL after the fall only: it took the target's own 0 bits in a read for STARTs, test_i2c_tgt_fmp_trace
;   shows it.)
;   Thread 0 (label start) takes the bits at the SCL rises. After each rise it reads SDA and SEQ with one IOR PINS,
;   5 to 8 cycles after the filtered edge: SDA as it was 5 to 8 cycles after the pin rise, inside tHIGH (0.26 us =
;   16 cycles). A SEQ level that differs from the one read at the last rise means a START since then: the byte in
;   progress is dropped and this rise is bit 1 of the address byte. The byte register r0 carries a mark bit (bit
;   8 at the byte start; the shift before the 8th bit's WAIT moves it into C) and the byte state above it (0
;   address byte, 1 pointer byte, 2 data byte; bits 8 to 10 when the byte is complete), so the bit loop needs no
;   counter, no memory word and no fourth register: 11 instructions between two WAITs. The limits are measured, not
;   counted (test/test_i2c_tgt_fmp.py sweeps at 60 MHz): the smallest SCL period with tLOW = tHIGH is 53 cycles
;   (1,132 kHz; the first byte after a START issues its bit-2 WAIT 12 instructions after the idle WAIT completed),
;   the smallest tLOW at a period of 60 is 27 (a read data bit at pin fall + 24 plus tSU;DAT = 3) and the smallest
;   tHIGH is 13 (the byte-end WAIT for the fall, issued 9 to 12 cycles after the rise edge); Fast-mode Plus asks
;   for 60, 30 and 16.
;   Byte end: the thread knows before the 8th bit's rise that it is the 8th (the mark is in C), reads the bit 5 to
;   8 cycles after the filtered rise and issues the WAIT for the SCL fall at once, 9 to 12 cycles after the rise:
;   before the fall, which comes 17 cycles after the filtered rise at tHIGH 0.26 us (16 cycles). (The first
;   version did the bit's work first and issued that WAIT 41 to 48 cycles after the rise: at tHIGH 30 it missed
;   the fall and took the next one, so its byte boundary slipped one clock pulse per byte; test_i2c_tgt_fmp_trace
;   shows it.) Then it holds SCL low (event HOLD = 16 cycles after the filtered fall: the pin 24 cycles after the
;   pin fall, before the controller can release SCL at tLOW 0.5 us = 30 cycles; the WAIT completion and the TADD
;   before the OUT allow nothing earlier with a lead of 4). While it holds SCL it
;   reads SEQ once more (a START after 7 bits makes this "byte" the START pulse itself: SCL is released with no
;   ACK and no memory write), decides on the ACK, writes the byte, puts the ACK on SDA and releases SCL TSU cycles
;   after the SDA event (Table 11 note [3]: a device that stretches must have its data valid by the set-up time
;   before it releases the clock; TSU 16 cycles against tr(max) + tSU;DAT = 120 + 50 ns = 11 cycles).
;   Transmit (read): each data bit is put on SDA HOLD cycles after the filtered SCL fall: the pin 24 cycles after
;   the pin fall, more than tf(max) 120 ns = 7 cycles after it (note [2]) and within tVD;DAT 0.45 us = 27 cycles.
;   After the 8th bit it holds SCL low, releases SDA for the controller's ACK, loads the next byte, releases SCL,
;   reads the ACK and SEQ at the rise of the ACK clock pulse and holds SCL low again after its fall while it tests
;   them. On an ACK it puts bit 1 of the next byte on SDA inside that held low period and releases SCL TSU cycles
;   later (note [3]); bits 2 to 8 follow the falls. On a NACK it takes the pointer back and releases SCL.
;   The map is data memory words MEM to MEM + 255 (one byte in each), the pointer is word PTR; thread 0 clears
;   them at the start (about 4,100 cycles).
;   A START inside a byte is handled in the receive direction (the byte is dropped). In the transmit direction the
;   next data bit is driven 24 cycles after the SCL fall, before SEQ can show a START that happened in the high
;   period before it (the START's SCL fall comes tHD;STA = 16 cycles after its SDA fall, SEQ 35 to 38): a
;   controller ends a read with a NACK before a STOP or a repeated START (UM10204 3.1.6, 3.1.10), so this case is
;   outside the protocol.
;
; Why:
;   fw/i2c_tgt.s reads SCL and SDA every 20 cycles while SCL is high to find a START or STOP. At Fast-mode Plus a
;   START shows (SCL high, SDA low) for tHD;STA = 16 cycles on the bus and falls between two reads at some
;   phases. A WAIT names one pin, so one thread cannot wait for an SDA edge and for the SCL edges at the same
;   time: the START detector is a second thread, and its result reaches the bit thread through a pin. The SCL level
;   before an SDA fall is a third thread's record of the SCL rise times in a data word: no thread can read a pin at
;   the cycle of an edge on another pin. (A WAIT that also kept the other input pins at the edge cycle would make
;   this a two-thread target.)
;   test/test_i2c_tgt_fmp.py measures the limits against a controller model written from UM10204 Rev. 7.0.
;
; Host words: none. The host loads the program, gives SCL and SDA (open drain) to thread 0 and SEQ (push-pull) to
;   thread 1, and starts thread 0 at start, thread 1 at det and thread 2 at rec (thread 2 writes RT within 30
;   cycles of its start; thread 0 clears the map for about 4,100 cycles before it releases the bus).
; Registers: thread 0: r0 byte with mark and state, r1 state, R/W or address, r2 pins or pointer, r3 the pins
;   read at the last SCL rise (the SEQ reference); thread 1: r0 SDA edge cycle, r1 pins, then rise - fall, r2 the
;   next SEQ level, r3 = RT; thread 2: r0 the rise edge cycle or the stale time, r1 = RT, r2 = 20,000.

        .equ    SCL, UIO6
        .equ    SDA, UIO7
        .equ    SEQP, UIO5      ; START flag pin (thread 1 output, push-pull)
        .equ    SEQ, 0x20       ; its bit in port PINS
        .equ    ADDR, 0x50      ; 7-bit target address
        .equ    MEM, 512        ; register map: data memory words MEM to MEM + 255
        .equ    PTR, 768        ; data memory word of the pointer
        .equ    RT, 769         ; data memory word: the cycle of the last SCL rise edge (thread 2 writes, thread 1 reads)
        .equ    HOLD, 16        ; SCL hold or SDA release after the filtered SCL fall (the pin 24 cycles after the pin fall)
        .equ    TXD, 16         ; data bit after the filtered SCL fall in a read (the pin 24 cycles after the pin fall)
        .equ    TSU, 16         ; SDA event to the SCL release while the thread holds SCL low (tr + tSU;DAT = 11)
        .equ    ACKO, 0         ; offset of the ACK and data events inside a held low period (the test's set-up control raises it)
        .equ    MARK, 0x100     ; byte register at a byte start: bit 8 is the mark that the 8th shift moves into C
        .equ    SPTR, 0x101     ; the same with state 1: pointer byte
        .equ    SDAT, 0x102     ; state 2: data byte

; ----- thread 0 (start): the bus
start:  LDI     r0, MEM
        LDI     r1, 257         ; map and PTR
        LDI     r2, 0
clr:    STX     r2, [r0]
        ADDI    r0, 1
        DJNZ    r1, clr
        TNOW    8
        OUT     SCL, 1          ; release both lines
        OUT     SDA, 1, 4
        IOR     r3, PINS        ; SEQ reference (thread 1 drives SEQ from its first slots, long before this)
idle:   WAIT    SCL, RISE, r2   ; clock pulses of another target's transfer, or the first after a START
        IOR     r2, PINS
        XOR     r3, r2
        ANDI    r3, SEQ
        BNE     startc          ; SEQ toggled: a START happened, this rise is bit 1 of the address byte
        MOV     r3, r2
        JMP     idle
startc: MOV     r3, r2          ; new SEQ reference
        LDI     r0, MARK + MARK ; the mark after the first shift, state 0: address byte
        ANDI    r2, 0x80
        BEQ     rbit
        ORI     r0, 1
rbit:   SHL     r0, 1           ; C = the mark: the next rise is the 8th bit (known before its WAIT, see last8)
        BCS     last8
rbitw:  WAIT    SCL, RISE, r2   ; bits 1 to 7: 11 instructions between two WAITs; the ACK path enters here
        IOR     r2, PINS        ; SDA and SEQ, 5 to 8 cycles after the filtered rise
        XOR     r3, r2
        ANDI    r3, SEQ
        BNE     startc          ; a START since the last rise: drop the byte
        MOV     r3, r2
        ANDI    r2, 0x80
        BEQ     rbit
        ORI     r0, 1
        JMP     rbit
last8:  WAIT    SCL, RISE, r2   ; the 8th bit
        IOR     r2, PINS        ; SDA and SEQ, 5 to 8 cycles after the filtered rise
        WAIT    SCL, FALL, r1, CT ; issued 9 to 12 cycles after the filtered rise, before the fall (17 at tHIGH 16)
        TADD    HOLD            ; T = the filtered fall, 7 cycles after the pin fall
        OUT     SCL, 0          ; hold SCL low: the pin 24 cycles after the pin fall, before tLOW (30) ends
        XOR     r3, r2
        ANDI    r3, SEQ
        BNE     startc2         ; a START since the last rise: this rise was bit 1 of an address byte
        MOV     r3, r2
        ANDI    r2, 0x80
        BEQ     bend
        ORI     r0, 1
bend:   MOV     r1, r0
        SHR     r1, 8           ; state
        BNE     data
        MOV     r1, r0          ; address byte
        ANDI    r1, 1           ; R/W
        SHR     r0, 1
        ANDI    r0, 0x7F
        CMPI    r0, ADDR
        BNE     nomatch
        IOR     r2, PINS        ; a START after 7 bits: this "byte" was the START pulse itself
        XOR     r2, r3
        ANDI    r2, SEQ
        BNE     restart
        MOV     r1, r1
        BNE     rd
        TNOW    8
        OUT     SDA, 0, ACKO    ; ACK
        LDI     r0, SPTR + SPTR ; write: the pointer byte comes next (pre-shifted: the ACK path enters the bit loop at rbitw)
        JMP     ack
nomatch: TNOW   8
        OUT     SCL, 1          ; not this target: no ACK, release SCL
        JMP     idle
restart: TNOW   8
        OUT     SCL, 1          ; release SCL; idle sees the SEQ toggle at the first clock pulse after the START
        JMP     idle
startc2: MOV    r3, r2          ; new SEQ reference: the held rise was bit 1 of an address byte (r2 = the pins at that rise)
        LDI     r0, MARK + MARK ; the mark after the first shift, state 0: address byte
        ANDI    r2, 0x80
        BEQ     startc3
        ORI     r0, 1
startc3: SHL    r0, 1           ; the second shift: bit 2 comes next
        TNOW    8
        OUT     SCL, 1          ; release the hold: the clock pulse of bit 2 follows
        JMP     rbitw           ; the WAIT for its rise is issued 8 cycles after the OUT, before the rise edge (16)
data:   IOR     r2, PINS        ; a START after 7 bits: no memory write, no ACK
        XOR     r2, r3
        ANDI    r2, SEQ
        BNE     restart
        CMPI    r1, 1
        BNE     wr
        ANDI    r0, 0xFF        ; pointer byte
        LDI     r1, PTR
        STX     r0, [r1]
        LDI     r0, SDAT + SDAT ; data bytes next (pre-shifted, see rbitw)
        JMP     ackd
wr:     LDI     r1, PTR
        LDX     r2, [r1]        ; pointer
        ANDI    r0, 0xFF
        LDI     r1, MEM
        ADD     r1, r2
        STX     r0, [r1]        ; map[pointer] = byte
        ADDI    r2, 1
        ANDI    r2, 0xFF
        LDI     r1, PTR
        STX     r2, [r1]        ; pointer + 1 (it wraps at 256)
        LDI     r0, SDAT + SDAT ; pre-shifted, see rbitw
ackd:   TNOW    8
        OUT     SDA, 0, ACKO    ; ACK
ack:    TADD    TSU
        OUT     SCL, 1          ; release SCL TSU cycles after the ACK: the ACK clock pulse
        WAIT    SCL, FALL, r2, CT
        TADD    HOLD
        OUT     SDA, 1          ; release SDA after the ACK clock pulse: the pin 24 cycles after the pin fall
        JMP     rbitw           ; r0 is pre-shifted: the WAIT for bit 1 is issued 16 cycles after the fall completed
rd:     TNOW    8
        OUT     SDA, 0, ACKO    ; ACK of the address; SCL stays low while the first byte is loaded
        LDI     r1, PTR
        LDX     r2, [r1]
        LDI     r1, MEM
        ADD     r1, r2
        LDX     r0, [r1]        ; first byte: map[pointer]
        ADDI    r2, 1
        ANDI    r2, 0xFF
        LDI     r1, PTR
        STX     r2, [r1]        ; pointer + 1
        SHL     r0, 8
        LDI     r1, 8
        TADD    TSU
        TSYNC   8
        OUT     SCL, 1          ; release SCL: the ACK clock pulse of the address
tbit:   WAIT    SCL, FALL, r2, CT ; the fall that ends the clock pulse before this bit
        TADD    TXD
        OUT     SDA, r0<<       ; data bit (1: released): the pin 24 cycles after the pin fall
        DJNZ    r1, tbit
        WAIT    SCL, FALL, r2, CT ; the fall of the 8th bit's clock pulse
        TADD    HOLD
        OUT     SCL, 0          ; hold SCL low while the next byte is loaded: the pin 24 cycles after the pin fall
        OUT     SDA, 1, 4       ; release SDA for the controller's ACK: 28 cycles after the fall, inside the held low
        LDI     r1, PTR
        LDX     r2, [r1]
        LDI     r1, MEM
        ADD     r1, r2
        LDX     r0, [r1]        ; next byte: map[pointer]
        ADDI    r2, 1
        ANDI    r2, 0xFF
        LDI     r1, PTR
        STX     r2, [r1]        ; pointer + 1 (taken back after a NACK)
        SHL     r0, 8
        TSYNC   8
        OUT     SCL, 1          ; release SCL: the ACK clock pulse
txack:  WAIT    SCL, RISE, r2   ; the controller's ACK or NACK
        IOR     r2, PINS        ; SDA and SEQ, 5 to 8 cycles after the filtered rise
        WAIT    SCL, FALL, r1, CT ; issued 9 to 12 cycles after the filtered rise, before the fall (as last8)
        TADD    HOLD
        OUT     SCL, 0          ; hold SCL low while the ACK is tested: the pin 24 cycles after the pin fall
        XOR     r3, r2
        ANDI    r3, SEQ
        BNE     startc2         ; a START instead: bit 1 of an address byte
        MOV     r3, r2
        ANDI    r2, 0x80
        BNE     nack
        TNOW    8
        OUT     SDA, r0<<, ACKO ; bit 1 of the next byte, inside the held low period
        TADD    TSU
        OUT     SCL, 1          ; release SCL TSU cycles after the data (note [3]): the clock pulse of bit 1
        LDI     r1, 7           ; bits 2 to 8 follow the falls
        JMP     tbit
nack:   LDI     r1, PTR         ; the byte loaded after the last one is not sent: pointer back
        LDX     r2, [r1]
        ADDI    r2, -1
        ANDI    r2, 0xFF
        STX     r2, [r1]
        TNOW    8
        OUT     SCL, 1          ; release SCL: the controller sends a STOP or a repeated START
        JMP     idle

; ----- thread 1 (det): START detector
det:    LDI     r2, 0
        TNOW    8
        OUT     SEQP, r2        ; SEQ = 0 with OE = 1 from the start: thread 0 reads it back through PINS
        LDI     r2, 1           ; the next level
        LDI     r3, RT
det1:   WAIT    SDA, FALL, r0   ; r0 = the SDA edge cycle (7 after the pin fall)
        IOR     r1, PINS        ; SCL as it was 5 to 8 cycles after the SDA fall at the pin
        ANDI    r1, 0x40
        BEQ     det1            ; SCL low: a data change 0 to tLOW - 9 cycles after an SCL fall
        LDX     r1, [r3]        ; the last SCL rise edge (thread 2), read 21 to 24 cycles after the SDA edge: after
        SUB     r1, r0          ; the store of a rise 3 to 8 cycles after the SDA fall (isa 3.3). rise - fall
        BMI     det2            ; negative: the last rise was before the fall, SCL high on both sides: a START
        JMP     det1            ; 3 to 8: a data change 3 to 8 cycles before an SCL rise (SCL low before the fall)
det2:   TNOW    8
        OUT     SEQP, r2        ; a START: toggle SEQ (on the pins 49 to 52 cycles after the SDA fall)
        XORI    r2, 1
        JMP     det1

; ----- thread 2 (rec): the time of the last SCL rise edge, in data word RT, for the START detector
rec:    LDI     r1, RT
        LDI     r2, 625
        SHL     r2, 5           ; 20,000
        NOW     r0
        SUB     r0, r2
        STX     r0, [r1]        ; RT = a time 20,000 cycles in the past, before the first START can come
rec1:   NOW     r0
        SUB     r0, r2          ; if no rise comes before the timeout, r0 keeps this: 20,000 to 24,000 cycles in the past
        TNOW    0
        TADD    4000            ; timeout 4,000 cycles on (the difference in thread 1 stays negative, no 16-bit wrap)
        WAIT    SCL, RISE, r0, TO
        STX     r0, [r1]        ; the rise edge cycle, stored 12 to 15 cycles after the rise edge
        JMP     rec1            ; the next WAIT is issued 33 to 36 cycles after the rise edge (period >= 37)

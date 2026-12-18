; fw/i2c_ctl_fmp2.s - I2C controller with Fast-mode Plus timing (SCL 1 MHz at 60 MHz) that waits for the SCL rise at
; every bit, on two threads: START, repeated START, STOP, write, read, ACK and NACK, arbitration loss, clock
; stretching at any bit.
;
; What it does:
;   The host words and the replies are those of fw/i2c_ctl.s and fw/i2c_ctl_fmp.s; the host gives them to thread 1
;   and reads them from thread 1. Pins: SCL = uio[6] (thread 0, open drain), SDA = uio[7] (thread 1, open drain),
;   S = uio[0] and G = uio[1] (thread 1, push-pull; not bus pins). fw/i2c_ctl_fmp.s times bits 2 to 9 of a byte
;   without waiting for the SCL rise and so does not see a target that stretches the clock inside a byte (NXP
;   UM10204 Rev. 7.0, 3.1.9). Here every bit waits for the SCL rise; one thread cannot do that at 1 MHz (fw/i2c_ctl_fmps.s
;   measures 833 kHz), so the work is split:
;   - Thread 0 (clock): after a START it makes 9 clock pulses per byte: TADD TLOW; OUT SCL, 1; WAIT SCL, RISE (CT);
;     TADD THIGH; OUT SCL, 0; DJNZ. Then it polls S (a level that thread 1 toggles at each decision, read with IOR
;     PINS against the level last seen, so no edge is missed) and reads G: 1 = clock the next byte, 0 = release SCL
;     and wait for the next START (S toggles again; then WAIT SDA, FALL; TADD THDSTA; OUT SCL, 0).
;   - Thread 1 (data): START, the data bits, the arbitration check, the bus levels for the host, repeated START and
;     STOP. Bit loop: SHL r2 (C = check); WAIT SCL, RISE (CT); TADD TSMP; SAMPLE SDA (the pin level TSMP cycles after
;     the rise); TADD THD; BES; BCS lost; OUT SDA, r0<< (the next bit, HD after the SCL fall); MOV; BMI. Both threads
;     take the time of the same filtered edge, so thread 1 knows thread 0's fall time (edge + THIGH) without a signal.
;   Slot counts (e = the filtered SCL rise edge, 7 cycles after the pin rise, docs/isa.md 6.1, 6.3): thread 0 issues
;   OUT SCL, 0 at e + 9..12 for the time e + THIGH (THIGH >= 16); its OUT SCL, 1 at e + 21..24 for e + THIGH + TLOW.
;   Thread 1 issues SAMPLE at e + 9..12 for e + TSMP (TSMP >= 16); OUT SDA at e + 29..36 for e + TSMP + THD = e + 40;
;   its next WAIT at e + 45..52, which must be before the next rise edge e + THIGH + TLOW + 8: TLOW >= 29. The
;   values below are the measured limits plus margin (test/test_i2c_fmp2.py: model sweep to the first late event or
;   missed edge, RTL in lockstep).
;   Bus times at 60 MHz (pin edges 1 cycle after the event; UM10204 Table 11 Fm+ column, PDF page 44): tHIGH =
;   THIGH + 8 = 24 cycles (0.4 us, minimum 0.26 us); tLOW = TLOW = 36 cycles (0.6 us, minimum 0.5 us); period 60
;   cycles = 1.000 MHz (fSCL maximum); tHD;DAT = tVD;DAT = 24 cycles (0.4 us; maximum 0.45 us); tSU;DAT = 12 cycles
;   (0.2 us, minimum 50 ns); tHD;STA = THDSTA + 8 = 24 cycles; tSU;STA, tSU;STO 16 + 8 cycles or more; tBUF 30 or more.
;   A target that holds SCL low after any bit delays the rise; both threads wait for it, and the HIGH period starts
;   at the real rise. After the ACK bit the loop puts one more bit on SDA: bit 6 of the byte word is set to 1 before
;   the byte, so that bit releases SDA (the host's STOP flag in that bit is kept in bit 6 of the check word first).
;   After an arbitration loss thread 1 reports the word (bit 15 = 1), tells thread 0 to release SCL after the byte
;   (UM10204 3.1.8: a controller that loses can clock to the end of the byte), waits until SCL stays high and takes
;   the next host word as a new transfer; the host must not queue words after a byte that can lose (as fw/i2c_ctl.s).
;
; Why:
;   The close plan's I-b. The pads cannot drive Fast-mode Plus currents (docs/verification.md section 9: 7.6 mA at
;   0.4 V at the slow corner, 20 mA needed), so a bus at 1 MHz needs an Fm+ buffer between the chip pins and the bus
;   (docs/info.md, External hardware).
;
; Registers, thread 0: r0, r1 scratch, r2 S level last seen, r3 clock count.
; Registers, thread 1: r0 byte word, r1 WAIT time and return address, r2 check word (bit 6: STOP), r3 bus levels
;   and count mark (sig uses r3 as scratch, so each byte calls sig before bset).

        .equ    SCL, UIO6       ; thread 0
        .equ    SDA, UIO7       ; thread 1
        .equ    S, UIO0         ; thread 1: toggles at each decision for thread 0
        .equ    G, UIO1         ; thread 1: 1 = clock the next byte, 0 = release SCL
        .equ    THIGH, 16       ; thread 0: SCL fall event after the filtered rise edge (16 or more); pin tHIGH = THIGH + 8
        .equ    TLOW, 36        ; thread 0: SCL release event after the fall event (29 or more); pin tLOW = TLOW
        .equ    THDSTA, 16      ; thread 0: SCL fall event after the filtered SDA fall edge; pin tHD;STA = THDSTA + 8
        .equ    TSMP, 16        ; thread 1: SDA sample after the filtered rise edge (16 or more)
        .equ    THD, 24         ; thread 1: SDA change after the sample time = THIGH + HD - TSMP, HD = 24 after the fall
        .equ    TBIT1, 48       ; thread 1: bit 1 after the START event = THDSTA + 8 + HD
        .equ    TGO, 56         ; thread 1: START event after the S toggle event (thread 0 polls S, then waits for SDA)
        .equ    TSUSTA, 16      ; tSU;STA 0.26 us (pin: + 8)
        .equ    TSUSTO, 16      ; tSU;STO 0.26 us (pin: + 8)
        .equ    TBUF, 30        ; tBUF 0.5 us

; ---- thread 0: clock ----
clock:  TNOW    16
        TWAIT                   ; thread 1 has driven S by now
        IOR     r2, PINS
        ANDI    r2, 1           ; S level last seen
t0idle: IOR     r1, PINS
        ANDI    r1, 1
        CMP     r1, r2
        BEQ     t0idle          ; S toggled: a START comes
        MOV     r2, r1
        WAIT    SDA, FALL, r1, CT ; START
        TADD    THDSTA
        OUT     SCL, 0          ; T = SCL fall
clk9:   LDI     r3, 9
clk:    TADD    TLOW
        OUT     SCL, 1
        WAIT    SCL, RISE, r1, CT ; T = SCL rise (clock stretching by the target at any bit)
        TADD    THIGH
        OUT     SCL, 0          ; T = SCL fall
        DJNZ    r3, clk
bend:   IOR     r1, PINS        ; the decision of thread 1 after the byte: S toggles, G = 1 next byte, 0 release
        MOV     r0, r1
        ANDI    r0, 1
        CMP     r0, r2
        BEQ     bend
        MOV     r2, r0
        ANDI    r1, 2
        BEQ     rel
        TSYNC   8               ; next byte: SCL stays low until thread 1 has set bit 1 (it has: S came after it)
        JMP     clk9
rel:    TSYNC   8
        TADD    TLOW
        OUT     SCL, 1          ; release for a repeated START or a STOP (thread 1 then waits for the rise)
        JMP     t0idle

; ---- thread 1: data ----
data:   TNOW    8
        OUT     S, 0            ; defined levels of the two signal pins
        OUT     G, 0, 4
t1idle: JAL     r1, get
        TSYNC   20              ; T stays at the tBUF time after a STOP
        JAL     r1, sig         ; thread 0 arms its wait for the START
        TADD    TGO
        OUT     SDA, 0          ; START: SDA low while SCL is high
start1: TADD    TBIT1           ; T = thread 0's SCL fall + HD
        JAL     r1, bset
        OUT     SDA, r0<<       ; bit 1
bit:    SHL     r2, 1           ; C = 1: check this bit
        WAIT    SCL, RISE, r1, CT ; T = SCL rise
        TADD    TSMP
        SAMPLE  SDA, r3<<       ; SDA TSMP cycles after the rise (the pin level 7 cycles before the sample time)
        TADD    THD             ; T = SDA change of the next bit, HD after thread 0's SCL fall
        BES     ok              ; bus 1
        BCS     lost            ; sent 1 and checked, bus 0: arbitration lost
ok:     OUT     SDA, r0<<       ; next bit (after the ACK bit: SDA released, bit 6 in bset)
        MOV     r3, r3
        BMI     bit
        PUSH    r3
        SHL     r2, 1           ; C = STOP (bit 6 of the check word, 9 shifts later)
        BCS     stop
        JAL     r1, get
        BCC     nbyte           ; no START: next byte
        TNOW    20              ; repeated START: SDA is released; thread 0 releases SCL
        OUT     G, 0
        JAL     r1, sig
        WAIT    SCL, RISE, r1, CT
        TNOW    20
        JAL     r1, sig         ; thread 0 arms its wait for the START
        TADD    TGO
        OUT     SDA, 0          ; repeated START, tSU;STA after the rise
        JMP     start1
nbyte:  TNOW    20
        OUT     G, 1
        JAL     r1, sig         ; thread 0 clocks the next byte (TSYNC 8 + TLOW after it has seen S)
        JAL     r1, bset        ; after sig: sig uses r3, bset sets the count mark in r3
        TNOW    8
        OUT     SDA, r0<<       ; bit 1 while thread 0 still holds SCL low
        JMP     bit
stop:   TNOW    8
        OUT     SDA, 0          ; SDA low while SCL is low
        TNOW    20
        OUT     G, 0
        JAL     r1, sig         ; thread 0 releases SCL
        WAIT    SCL, RISE, r1, CT
        TADD    TSUSTO
        OUT     SDA, 1          ; STOP
        TADD    TBUF
        JMP     t1idle
lost:   PUSH    r3              ; bit 15 = 1 (count mark not complete)
        TNOW    20
        OUT     G, 0
        JAL     r1, sig         ; thread 0 releases SCL after this byte
lwait:  NOW     r1
        ADDI    r1, 200
        TSET    r1
        WAIT    SCL, FALL, r1, TO ; no SCL fall for 200 cycles: thread 0 has released SCL
        BES     lwait
        JMP     t1idle
bset:   MOV     r3, r0          ; byte set-up: STOP flag (bit 6 after get) into bit 6 of the check word
        ANDI    r3, 0x40
        OR      r2, r3
        LDI     r3, 0x1FE
        SHL     r3, 6           ; 0x7F80: bit 15 stays 1 for 8 shifts, then 0
        ORI     r0, 0x40        ; the 10th shift of the byte word releases SDA after the ACK bit
        JR      r1
sig:    IOR     r3, PINS        ; toggle S at T + 7 (G is set before the call)
        XORI    r3, 1
        OUT     S, r3, 7
        JR      r1
get:    TSYNC   16              ; keep T near now while there is no word (isa 7)
        PULL.NB r0
        BEC     get
        PULL    r2
        TSYNC   24
        SHL     r0, 1           ; C = START; P to bits 15 to 7, STOP to bit 6
        JR      r1

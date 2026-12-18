; fw/i2c_ctl_fmps.s - I2C controller with Fast-mode Plus timing that waits for the SCL rise at every bit (one thread):
; START, repeated START, STOP, write, read, ACK and NACK, arbitration loss, clock stretching at any bit.
;
; What it does:
;   The host words, the replies and the pins are those of fw/i2c_ctl.s and fw/i2c_ctl_fmp.s (SCL = uio[6],
;   SDA = uio[7], open drain, external pull-ups). The difference to fw/i2c_ctl_fmp.s is the bit loop: every bit
;   waits for the SCL rise (WAIT RISE with CT), so a target that holds SCL low inside a byte (bit-level clock
;   stretching, NXP UM10204 Rev. 7.0, 3.1.9) is seen, and the HIGH period of every bit starts at the real rise.
;   fw/i2c_ctl_fmp.s times bits 2 to 9 without a wait and runs at 1 MHz; the wait at every bit costs slots, so this
;   program runs at a longer period. The period is measured, not counted, by test/test_i2c_fmp2.py (model sweep
;   of TLOW and THIGH to the first late event, and the RTL in lockstep); the .equ values below are the measured
;   limits plus the margin named there.
;   Bit loop (slots of 4 cycles; e = the filtered SCL rise edge, 7 cycles after the pin rise, docs/isa.md 6.1, 6.3):
;     the WAIT completes 1 to 4 cycles after e; TADD THIGH; OUT SCL, 0 is issued at e + 9..12 for the time e + THIGH
;     (lead 4 or more needs THIGH >= 16); SAMPLE SDA reads the pin level 7 cycles before the fall time; TADD HD;
;     BES; BCS; OUT SDA, r0<< is issued at e + 33..40 for the time e + THIGH + HD (HD >= 24 with THIGH 20); MOV;
;     BMI; SHL r2; TADD; OUT SCL, 1 is issued at e + 53..60 for the time e + THIGH + TLOW (TLOW >= 44 with THIGH 20).
;   Bus times at 60 MHz with the values below (pin edges 1 cycle after the event, UM10204 Table 11 Fm+ column,
;   PDF page 44): tHIGH = THIGH + 8 = 28 cycles (0.467 us, minimum 0.26 us); tLOW = TLOW = 44 cycles (0.733 us,
;   minimum 0.5 us); period 72 cycles = 833 kHz (fSCL maximum 1000 kHz); tHD;DAT = tVD;DAT = HD = 24 cycles
;   (0.4 us; maximum 0.45 us); tSU;DAT = TLOW - HD = 20 cycles (0.333 us, minimum 50 ns); tHD;STA 20 + 1, tSU;STA,
;   tSU;STO 16 + 8, tBUF 30 cycles or more.
;   After the ACK bit the loop puts one more bit on SDA: bit 6 of the byte word is set to 1 before the byte, so that
;   bit releases SDA (the STOP flag, which the host puts in that bit, is kept in bit 6 of the check word first).
;
; Why:
;   The close plan's I-b: a controller that sees clock stretching inside a byte. UM10204 3.1.9 allows a target to
;   hold SCL low after any bit. The pads cannot drive Fast-mode Plus currents (docs/verification.md section 9:
;   7.6 mA at 0.4 V at the slow corner, 20 mA needed), so a bus at this rate needs an Fm+ buffer between the chip pins
;   and the bus (docs/info.md, External hardware).
;
; Registers: r0 byte word, r1 WAIT time and return address, r2 check word (bit 6: STOP), r3 bus levels and count mark.

        .equ    SCL, UIO6
        .equ    SDA, UIO7
        .equ    THIGH, 20       ; SCL fall event after the filtered rise edge (16 or more); pin tHIGH = THIGH + 8
        .equ    HD, 24          ; SDA event after the SCL fall event (24 or more with THIGH 20); pin tHD;DAT = HD
        .equ    TLOW, 44        ; SCL release event after the SCL fall event (44 or more with THIGH 20); pin tLOW = TLOW
        .equ    TSUSTA, 16      ; tSU;STA 0.26 us (pin: + 8)
        .equ    THDSTA, 20      ; tHD;STA 0.26 us
        .equ    TSUSTO, 16      ; tSU;STO 0.26 us (pin: + 8)
        .equ    TBUF, 30        ; tBUF 0.5 us

idle:   JAL     r1, get
        OUT     SDA, 0          ; START: SDA low while SCL is high
start2: TADD    THDSTA
        OUT     SCL, 0          ; T = SCL fall
byte:   LDI     r3, 0x1FE
        SHL     r3, 6           ; 0x7F80: bit 15 stays 1 for 8 shifts, then 0
        MOV     r1, r0
        ANDI    r1, 0x40        ; STOP flag of the byte word (bit 6 after get)
        OR      r2, r1          ; kept in bit 6 of the check word: at bit 15 after the 9 shifts of the loop
        ORI     r0, 0x40        ; the 10th shift of the byte word releases SDA after the ACK bit
        TADD    HD
        OUT     SDA, r0<<       ; bit 1, HD after the SCL fall
bit:    SHL     r2, 1           ; C = 1: check this bit
        TADD    TLOW - HD       ; T = SCL release
        OUT     SCL, 1
        WAIT    SCL, RISE, r1, CT ; T = SCL rise (clock stretching by the target at any bit)
        TADD    THIGH           ; T = SCL fall
        OUT     SCL, 0
        SAMPLE  SDA, r3<<       ; SDA at the fall time: the pin level 7 cycles before it (filter)
        TADD    HD              ; T = SDA change of the next bit
        BES     ok              ; bus 1
        BCS     lost            ; sent 1 and checked, bus 0: arbitration lost
ok:     OUT     SDA, r0<<       ; next bit (after the ACK bit: SDA released, bit 6 above)
        MOV     r3, r3
        BMI     bit
        PUSH    r3
        SHL     r2, 1           ; C = STOP (bit 6 of the check word, 9 shifts later)
        BCS     stop
        JAL     r1, get
        BCC     byte            ; no START: next byte
        OUT     SDA, 1, 7       ; repeated START: SDA high while SCL is low
        TADD    TLOW
        OUT     SCL, 1
        WAIT    SCL, RISE, r1, CT
        TADD    TSUSTA
        OUT     SDA, 0
        JMP     start2
stop:   TSYNC   16              ; lead for the next event
        OUT     SDA, 0, 7
        TADD    TLOW
        OUT     SCL, 1
        WAIT    SCL, RISE, r1, CT
        TADD    TSUSTO
        OUT     SDA, 1
        TADD    TBUF
        JMP     idle
lost:   PUSH    r3              ; bit 15 = 1 (count mark not complete)
        JMP     idle
get:    TSYNC   16              ; keep T near now while there is no word (isa 7)
        PULL.NB r0
        BEC     get
        PULL    r2
        TSYNC   24
        SHL     r0, 1           ; C = START; P to bits 15 to 7, STOP to bit 6
        JR      r1

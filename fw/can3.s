; fw/can3.s - CAN 2.0A node (standard format) on three threads: transmitter with arbitration (thread 0,
; start at label tx), bus sampler (thread 1, label rx1), receiver with destuffing, CRC-15 check and ACK
; (thread 2, label rx2).
;
; What it does:
;   The sampler of fw/can4.s in front of the receiver of fw/can.s: thread 1 synchronizes on the bus
;   edges, samples at SP and gives each sampled bit to thread 2 through two uio pins (RAW = uio[0]
;   the bit, RAWS = uio[1] changes at each sample; a uio pin with OE = 1 reads its own value, docs/isa.md
;   5.1); thread 2 takes the bit at the RAWS edge, removes the stuff bits, computes the CRC-15, collects
;   the destuffed bits into host words, finds the last CRC bit from RTR and the DLC, and sends the ACK
;   slot (an event at the start of the slot) when the CRC matches and thread 0 does not send the frame.
;   Pins: CAN_RX = ui_in[4]; TXA = uio[4] (thread 0) and TXB = uio[5] (thread 2), open drain, wired
;   together to the transceiver TXD with a pull-up; RAW and RAWS must not be loaded or driven on the
;   board. BT and SP (cycles) are set with .equ when the host assembles the file.
;
; Why:
;   The half-way split between fw/can.s (2 threads) and fw/can4.s (4 threads): thread 2's work per bit
;   (about 35 slots) only has to fit in one bit time, because the resynchronization is in thread 1,
;   but it is more than the 30 slots of a bit at 500 kbit/s. test/test_can2.py measures the smallest
;   bit time of all three programs; this file documents what a 3-thread node gives.
;
; Host words to thread 0, and from thread 0: as fw/can.s. Words from thread 2 for each frame on the
;   bus: as thread 1 of fw/can.s (first word 12 bits, then 16-bit words, the rest under a mark bit,
;   then the CRC word: 0 = the CRC matches).
; Not done: as fw/can.s.

        .equ    RX, UI4
        .equ    TXA, UIO4
        .equ    TXB, UIO5
        .equ    RAW, UIO0       ; thread 1 to thread 2: the sampled bus bit
        .equ    RAWS, UIO1      ; thread 1 to thread 2: changes at each sample
        .equ    BT, 160         ; bit time in cycles (375 kbit/s at 60 MHz)
        .equ    SP, 88          ; sample point after the start of the bit (55 %)

; ----- thread 0: transmitter (as fw/can.s). r0 stream word, r1 bus levels, r2 bit count, r3 temporary.
tx:     TNOW    8
        OUT     TXA, 1          ; released
tidle:  PULL    r3              ; M
        ST      r3, TN
        PULL    r0              ; first stream word
        TSYNC   24
tw:     TADD    BT + BT + BT + BT + BT + BT - 47 ; T = 11 BT - 47 after the last bus edge (or the start); two TADDs
        TADD    BT + BT + BT + BT + BT  ; because one immediate holds at most 4,095 (fw/can4.s)
        WAIT    RX, ANY, r3, TO, CT ; one WAIT for the whole 11 bit times; an edge restarts it (the windowed wait of
        BES     tw              ; the first version hid edges in its re-issue gaps: fw/can4.s, test_can2_idle)
        TADD    44              ; SOF pin edge 11 bit times after the last bus edge
        LDI     r3, 1
        ST      r3, TXING       ; thread 2 must not ACK this frame
        LDI     r2, 16
ta:     ROR     r0, 15          ; next bit to bit 0
        OUT     TXA, r0
        TADD    SP
        DJNZ    r2, ta3
        JMP     fetch           ; bit 16 is after the arbitration field (13 bits and at most 2 stuff bits)
ta3:    SAMPLE  RX, r1<<
        TADD    BT - SP
        BES     ta              ; read recessive: no loss
        MOV     r3, r0
        ANDI    r3, 1
        BNE     lost            ; sent recessive, read dominant
        JMP     ta
fetch:  LD      r3, TN          ; last bit of a word: the next word is fetched before the sample of this
        ADDI    r3, -1          ; bit, so that the first OUT of the next word comes 5 slots after the
        BMI     tlast           ; sample and not 13 (fw/can.s needs BT >= SP + 72 for that path)
        ST      r3, TN
        PULL.NB r0
        LDI     r2, 16
        SAMPLE  RX, r1<<
        TADD    BT - SP
tb:     ROR     r0, 15
        OUT     TXA, r0
        TADD    SP
        DJNZ    r2, tb3
        JMP     fetch
tb3:    SAMPLE  RX, r1<<
        TADD    BT - SP
        JMP     tb
tlast:  SAMPLE  RX, r1<<        ; the last bit of the frame (no word left)
        TADD    BT - SP
tend:   PUSH    r1              ; bus levels of the last word
        LDI     r3, 0
        ST      r3, TXING
        JMP     tidle
lost:   LDI     r3, 0
        ST      r3, TXING
        LD      r3, TN          ; take the rest of the frame
dl:     ADDI    r3, -1
        BMI     dd
        PULL    r0
        JMP     dl
dd:     LDI     r3, 0
        NOT     r3, r3
        PUSH    r3              ; 0xFFFF: lost
        JMP     tidle

; ----- thread 1: bus sampler (as fw/can4.s). r0 bus history (8 bits), r1 RAWS level, r3 edge time.
rx1:    TNOW    12
        OUT     RAW, 1
        OUT     RAWS, 0
        LDI     r1, 0
ridle:  WAIT    RX, FALL, r3, CT ; SOF: hard synchronization, T = the edge cycle
        LDI     r0, 0
rsy:    TADD    SP - 24         ; synchronized: T = edge + SP - 24 (a time taken from the edge cycle needs
                                ; no correction for the synchronizer, docs/isa.md 6.3)
rs:     XORI    r1, 1           ; the RAWS level of this bit
        TADD    24              ; T = the sample point, SP cycles after the bit's pin edge
        SAMPLE  RX, r0<<
        TADD    16              ; hand-over: RAW at SP + 16, RAWS at SP + 20 (as fw/can4.s: the SAMPLE
        OUT     RAW, r0         ; completes in the first slot after SP, so the two OUTs need two times
        OUT     RAWS, r1, 4     ; for a lead of 4 each)
        TADD    BT - 40         ; T = the next bit's last resynchronization time (its start + SP - 24)
        ANDI    r0, 0xFF
        CMPI    r0, 0xFF
        BEQ     ridle           ; 8 recessive bits in a row: the bus is idle
        WAIT    RX, FALL, r3, TO, CT ; issued 33 to 36 cycles after the sample point (as fw/can4.s: the next
        BEC     rs              ; bit's edge must come after that cycle, SP <= BT - 43; on the timeout path
        JMP     rsy             ; the SAMPLE is issued 17 to 20 cycles after the timeout, lead 4 to 7)

; ----- thread 2: receiver. r0 bus history, r1 CRC_RG(14:0) in bits 15 to 1, r2 destuffed bits with a
; word mark, r3 temporary; the field count in CNT.
rx2:    TNOW    8
        OUT     TXB, 1          ; released
r2q:    TADD    BT              ; no RAWS edge for BT + SP cycles (1.55 bit times): the frame ended
        TADD    SP
        WAIT    RAWS, ANY, r3, TO, CT
        BES     r2q
        LDI     r0, 0x55        ; history with no 5 equal bits: SOF is not a stuff bit
        LDI     r1, 0
        LDI     r2, 16          ; word mark at bit 4: the first word has 12 bits
        LDI     r3, 39          ; field count, step -2: negative at the 20th destuffed bit
        ST      r3, CNT
        WAIT    RAWS, ANY, r3, CT ; the SOF sample (no timeout)
        JMP     r2bb
r2b:    WAIT    RAWS, ANY, r3, TO, CT ; T = the edge
        BEC     r2q
r2bb:   IOR     r3, PINS
        ANDI    r3, 1           ; RAW = uio[0]: the sampled bit
        SHL     r0, 1
        OR      r0, r3          ; history, bit 0 = this bit
        LD      r3, CNT
        ADDI    r3, -2
        BMI     re1             ; the 20th destuffed bit: the DLC is known
        BEQ     last            ; the last CRC bit
        ST      r3, CNT
rw:     TADD    BT + SP         ; timeout of the next RAWS edge
        MOV     r3, r0
        ANDI    r3, 1
        SHL     r2, 1           ; C = the word mark
        OR      r2, r3
        BCC     rc
        PUSH.NB r2              ; 16 destuffed bits (12 in the first word)
        LDI     r2, 1
rc:     ROR     r0, 1           ; C = the bit (bit 0 of the history)
        BCS     c1
        SHL     r1, 1           ; bit 0: C = CRC_RG(14)
        BCC     q3
        JMP     q2
c1:     SHL     r1, 1           ; bit 1
        BCS     q3
q2:     ROR     r1, 8
        XORI    r1, 0x8B        ; xor 4599hex in bits 15 to 1 (8B32hex)
        ROR     r1, 8
        XORI    r1, 0x32
q3:     ROR     r0, 15          ; the history back
        MOV     r3, r0
        ANDI    r3, 0x1F
        BEQ     rbs             ; 5 equal bits: the next bit is a stuff bit
        CMPI    r3, 0x1F
        BEQ     rbs
        JMP     r2b
rbs:    WAIT    RAWS, ANY, r3, TO, CT ; a stuff bit: into the history only
        BEC     r2q
        IOR     r3, PINS
        ANDI    r3, 1
        TADD    BT + SP
        SHL     r0, 1
        OR      r0, r3
        JMP     r2b             ; the bit after a stuff bit is never a stuff bit
re1:    MOV     r3, r2
        ANDI    r3, 0x4F        ; RTR (bit 6) and DLC (r2: mark, RTR, IDE, r0, DLC)
        CMPI    r3, 0x40
        BCC     re2             ; data frame
        LDI     r3, 0           ; remote frame: no data field
re2:    SHL     r3, 4           ; 2 x 8 x DLC
        ADDI    r3, 28          ; + 2 x 15 CRC bits - 2: zero at the last CRC bit
        ST      r3, CNT
        JMP     rw
last:   MOV     r3, r0          ; the last CRC bit: into the word and the CRC, then the ACK decision
        ANDI    r3, 1
        SHL     r2, 1
        OR      r2, r3
        BCC     lc
        PUSH.NB r2
        LDI     r2, 1
lc:     ROR     r0, 1
        BCS     lc1
        SHL     r1, 1
        BCC     lq3
        JMP     lq2
lc1:    SHL     r1, 1
        BCS     lq3
lq2:    ROR     r1, 8
        XORI    r1, 0x8B
        ROR     r1, 8
        XORI    r1, 0x32
lq3:    MOV     r1, r1
        BNE     lna             ; CRC error: no ACK
        LD      r3, TXING
        MOV     r3, r3
        BNE     lna             ; thread 0 sends this frame
        ROR     r0, 15          ; the history back (lc rotated it). 5 equal bits at the end of the CRC sequence
        MOV     r3, r0          ; mean a stuff bit before the CRC delimiter (Part A page 22: stuffing covers SOF to
        ADDI    r3, 1           ; the CRC sequence): the ACK slot is then one bit later
        ANDI    r3, 0x1F
        CMPI    r3, 2
        BCS     lnst
        TADD    BT
lnst:   TADD    BT + BT - SP - 23 ; T = start of the ACK slot (this RAWS edge is SP + 23 cycles into the last CRC bit)
        OUT     TXB, 0          ; ACK slot
        TADD    BT
        OUT     TXB, 1          ; released at the ACK delimiter
lna:    PUSH.NB r2              ; the last destuffed bits under the mark
        PUSH.NB r1              ; CRC word: 0 = the CRC matches
        JMP     r2q
TN:     .word   0
TXING:  .word   0
CNT:    .word   0

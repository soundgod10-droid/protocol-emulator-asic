; fw/can4.s - CAN 2.0A node (standard format) on four threads for 500 kbit/s: transmitter with
; arbitration (thread 0, start at label tx), bus sampler (thread 1, label rx1), destuffing and frame
; parser (thread 2, label rx2), CRC-15 check and ACK (thread 3, label rx3).
;
; What it does:
;   Pins: CAN_RX = ui_in[4] (from the RXD output of a CAN transceiver, the bus level). TXA = uio[4]
;   (thread 0) and TXB = uio[5] (thread 3), both open drain, wired together to the TXD input of the
;   transceiver with a pull-up resistor (wired AND), as fw/can.s. Six more uio pins are channels
;   between the threads: each is an output of one thread that another thread reads back through its
;   input synchronizer (a uio pin with OE = 1 reads its own value, docs/isa.md 5.1), so an OUT in one
;   thread is an edge that a WAIT in the other thread sees 3 cycles later, at the time the writer set.
;   RAW = uio[0] and RAWS = uio[1] (thread 1 to thread 2: the sampled bus bit, and a level that changes
;   at each sample), BIT = uio[3] and BITS = uio[2] (thread 2 to thread 3: each destuffed bit and its
;   strobe; the strobe level is the bit count's parity, so the SOF strobe is a rise from the level 0 that
;   thread 2 drives at each frame start and that a frame's last CRC bit leaves), LAST = uio[6] (thread 2
;   to thread 3: 1 with the last CRC bit), TXING = uio[7] (thread 0 to thread 3: 1 while thread 0 sends,
;   so that thread 3 does not acknowledge the chip's own frame). These six pins must not be loaded or
;   driven on the board.
;   Thread 0: as fw/can.s (bus idle for 11 bit times, the host's stuffed stream, arbitration loss in
;   the first 15 bits, the bus levels of the last word or 0xFFFF), with one change: the next stream
;   word is fetched before the sample of a word's last bit, so that the first OUT of the next word is
;   5 slots after that sample and not 13 (fw/can.s needs BT >= SP + 72 cycles on that path: 160 at a
;   55 % sample point, measured in test/test_can2.py).
;   Thread 1 synchronizes on each SOF edge (hard synchronization) and on each recessive-to-dominant
;   edge up to SP - 24 cycles into a bit (resynchronization), samples the bus SP cycles after the
;   bit's pin edge, and gives the sampled bit to thread 2 after the sample point (RAW = the bit at
;   SP + 16, RAWS changes at SP + 20). After 8 recessive bits in a row (ACK delimiter and EOF) the bus
;   is idle: it waits for the next SOF edge with no timeout.
;   Thread 2 takes each sampled bit at the RAWS edge, removes the stuff bits (the bit after 5 equal
;   bits), gives each destuffed bit to thread 3 (BIT, BITS at the edge + 40), collects the destuffed
;   bits into host words, reads RTR and the DLC to find the last CRC bit, and marks that bit with LAST.
;   No RAWS edge for 1.55 bit times ends the frame.
;   Thread 3 waits for the rising SOF strobe while idle, takes each destuffed bit at the BITS edge,
;   computes the CRC-15, and at the bit marked LAST sends a dominant ACK slot (an event at the start of
;   the slot) when the CRC register is 0 and TXING is 0. No BITS edge for 3 bit times ends the frame (a
;   stuff bit makes a gap of 2 bit times).
;   Bit time BT and sample point SP in clock cycles are set with .equ when the host assembles the
;   file. Bosch CAN Specification 2.0 Part A: frame (pages 11 to 14), interframe space (19), stuffing
;   (22), bit monitoring (23), bit timing and synchronization (27 to 30).
;
; Why:
;   fw/can.s does the receiver's work (resynchronization, destuffing, CRC, words, ACK) in one thread,
;   and the resynchronization WAIT of the next bit must be issued before that bit's edge (docs/isa.md
;   6.3), so all the work after the sample point must fit in BT - SP cycles: 250 kbit/s (BT 240).
;   Here the work is spread over three threads that hand the bits on through pins: each thread's work
;   per bit only has to fit in one bit time (one slot every 4 cycles, docs/isa.md 3.1), and the
;   sampler issues its next WAIT 33 to 36 cycles after the sample point. A loop with n one-slot
;   instructions between two WAITs needs a period of at least 4 n + 9 cycles (the next WAIT must be
;   issued in a slot before the next edge cycle; measured in test/test_spi_tgt2.py and here): thread 2
;   has n = 23 at the bit after the DLC, thread 3 n = 17 per bit, and the ACK OUT of thread 3 executes
;   SP + 143 to 146 cycles into the last CRC bit for an event at its start + 2 BT (lead 2 BT - SP - 146,
;   at least 4; one bit later when a stuff bit follows the CRC sequence, which thread 2 flags on BIT
;   after the strobe). The cost: all four threads and six uio pins. fw/can3.s is the same with one receive thread after the sampler (3 threads); the
;   measured limits of fw/can.s, fw/can3.s and this file are in test/test_can2.py.
;
; Host words to thread 0, and the word from thread 0 for each frame: as fw/can.s.
; Words from thread 2 for each frame on the bus (PUSH.NB; the host must read them before four are
;   complete): the destuffed bits from SOF to the last CRC bit: first word 12 bits (SOF, identifier)
;   in bits 11 to 0, then words of 16 bits, then the rest under a mark bit (the highest 1).
; Word from thread 3 for each frame: the CRC register after the last CRC bit: 0 = the CRC matches.
; Limits: measured in test/test_can2.py (model: the smallest bit time at each sample point, the
;   other node's clock at -0.5 % and +0.5 %, transceiver loop delay 0 and 11 cycles, 4 start phases;
;   the RTL at 60 MHz): see the file's log and the stage record.
; Not done: as fw/can.s (error frames, overload frames, error counters, stuff and form error checks:
;   a stuff error shows as a CRC error and no ACK; DLC 9 to 15; bit errors after the arbitration
;   field). A frame whose last CRC bit thread 2 cannot find (a wrong DLC after a stuff error) ends at
;   the next quiet period of the channels.

        .equ    RX, UI4
        .equ    TXA, UIO4
        .equ    TXB, UIO5
        .equ    RAW, UIO0       ; thread 1 to thread 2: the sampled bus bit
        .equ    RAWS, UIO1      ; thread 1 to thread 2: changes at each sample
        .equ    BITS, UIO2      ; thread 2 to thread 3: changes at each destuffed bit
        .equ    BIT, UIO3       ; thread 2 to thread 3: the destuffed bit (bit 3 of PINS)
        .equ    LAST, UIO6      ; thread 2 to thread 3: 1 with the last CRC bit (bit 6 of PINS)
        .equ    TXING, UIO7     ; thread 0 to thread 3: 1 while thread 0 sends (bit 7 of PINS)
        .equ    BT, 120         ; bit time in cycles (500 kbit/s at 60 MHz)
        .equ    SP, 66          ; sample point after the start of the bit (55 %)

; ----- thread 0: transmitter (as fw/can.s). r0 stream word, r1 bus levels, r2 bit count, r3 temporary.
tx:     TNOW    12
        OUT     TXA, 1          ; released
        OUT     TXING, 0        ; not sending (the second OUT after TNOW 12 has a lead of 4, docs/isa.md 7)
tidle:  PULL    r3              ; M
        ST      r3, TN
        PULL    r0              ; first stream word
        TSYNC   24
tw:     TADD    BT + BT + BT + BT + BT + BT - 47 ; T = 11 BT - 47 after the last bus edge (or the start), in two
        TADD    BT + BT + BT + BT + BT  ; TADDs: one immediate holds at most 4,095, and 11 BT - 47 fits only for BT <= 376
        WAIT    RX, ANY, r3, TO, CT ; one WAIT for the whole 11 bit times. A bus edge: T = its time, and BES tw issues
        BES     tw              ; the WAIT again 17 to 20 cycles after the edge; the next edge comes at least BT - 6
                                ; cycles later. (The first version waited in 11 windows of BT - 47 cycles and issued
                                ; the WAIT again 17 to 20 cycles after each window end; an edge in that gap is not
                                ; seen, docs/isa.md 6.3, and at BT 120 an edge exactly 5 bit times after a seen edge,
                                ; every stuff bit after 5 equal bits, fell in it: a run of equal bits after it made a
                                ; false bus idle inside another node's frame. test/test_can2.py test_can2_idle.)
        TADD    44              ; SOF pin edge 11 bit times after the last bus edge: the end of the
                                ; intermission, when other waiting nodes start too (Part A page 19)
        OUT     TXING, 1        ; thread 3 must not ACK this frame (visible to it 8 cycles after the SOF)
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
tend:   OUT     TXING, 0        ; T = the start of the next bit (lead BT - SP - 12)
        PUSH    r1              ; bus levels of the last word
        JMP     tidle
lost:   OUT     TXING, 0        ; T = the start of the next bit; issued SP + 25 to 28 cycles into this bit
        LD      r3, TN          ; take the rest of the frame
dl:     ADDI    r3, -1
        BMI     dd
        PULL    r0
        JMP     dl
dd:     LDI     r3, 0
        NOT     r3, r3
        PUSH    r3              ; 0xFFFF: lost
        JMP     tidle

; ----- thread 1: bus sampler. r0 bus history (8 bits), r1 RAWS level, r3 edge time.
rx1:    TNOW    12
        OUT     RAW, 1
        OUT     RAWS, 0         ; both channel pins driven from the start: no edge before the first sample
        LDI     r1, 0
ridle:  WAIT    RX, FALL, r3, CT ; SOF: hard synchronization, T = the edge cycle
        LDI     r0, 0
rsy:    TADD    SP - 24         ; synchronized: T = edge + SP - 24. The edge cycle is 2 cycles after the
                                ; pin edge and a time taken from it needs no correction (docs/isa.md 6.3)
rs:     XORI    r1, 1           ; the RAWS level of this bit (a free slot before the sample)
        TADD    24              ; T = the sample point, SP cycles after the bit's pin edge
        SAMPLE  RX, r0<<
        TADD    16              ; hand-over: RAW at SP + 16, RAWS at SP + 20. The SAMPLE completes in the
        OUT     RAW, r0         ; first slot after SP (docs/isa.md 3.2), so the OUTs are issued 9 to 12 and
        OUT     RAWS, r1, 4     ; 13 to 16 cycles after SP: each needs its own time for a lead of 4
        TADD    BT - 40         ; T = the next bit's last resynchronization time (its start + SP - 24)
        ANDI    r0, 0xFF
        CMPI    r0, 0xFF
        BEQ     ridle           ; 8 recessive bits in a row (ACK delimiter and EOF): the bus is idle
        WAIT    RX, FALL, r3, TO, CT ; issued 33 to 36 cycles after the sample point; the next bit's edge
        BEC     rs              ; must come after that cycle (with the other node 0.5 % fast and no edge for
        JMP     rsy             ; 10 bits it comes BT - 6 cycles after this one: SP <= BT - 43). Timeout:
                                ; the bit grid, T = that bit's start + SP - 24; the SAMPLE is then issued
                                ; 17 to 20 cycles after the timeout for a lead of 4 to 7. Edge: T = the edge.

; ----- thread 2: destuffing and frame parser. r0 bus history, r1 count of destuffed bits down to the next
; decision (DJNZ; its bit 0 is the BITS level: 1 at SOF, 0 at the 20th bit and at the last CRC bit), r2
; destuffed bits with a word mark, r3 temporary. The longest path between two WAITs is the 20th destuffed
; bit (the first after the DLC): 23 slots; a normal bit 18 (20 at a word end); a stuff bit 7.
rx2:    TNOW    16
        OUT     BIT, 0
        OUT     BITS, 0
        OUT     LAST, 0
r2q:    TADD    BT              ; no RAWS edge for BT + SP cycles (1.55 bit times): the frame ended
        TADD    SP
        WAIT    RAWS, ANY, r3, TO, CT
        BES     r2q
        TNOW    8               ; a new frame: the strobe level starts at 0 (thread 3 waits for its rise)
        OUT     BITS, 0
        LDI     r0, 0x55        ; history with no 5 equal bits: SOF is not a stuff bit
        LDI     r1, 20          ; 0 at the 20th destuffed bit: the DLC is known
        LDI     r2, 16          ; word mark at bit 4: the first word has 12 bits
        WAIT    RAWS, ANY, r3, CT ; the SOF sample (no timeout: the bus can be idle for long)
        JMP     rb1b
; the bits up to the DLC
rb1:    WAIT    RAWS, ANY, r3, TO, CT ; T = the edge
        BEC     r2q
rb1b:   IOR     r3, PINS
        ANDI    r3, 1           ; RAW = uio[0]: the sampled bit
        DJNZ    r1, rc1         ; the 20th destuffed bit falls through
re1:    TADD    40              ; the 20th destuffed bit: hand it on, then count to the last CRC bit
        OUT     BIT, r3
        OUT     BITS, r1        ; level 0
        TADD    BT + SP - 40
        SHL     r2, 1
        OR      r2, r3          ; r2: mark, RTR (bit 7), IDE, r0, DLC in bits 4 to 1, this bit (never a word end)
        SHL     r0, 1
        OR      r0, r3
        MOV     r1, r2
        ANDI    r1, 0x9E        ; RTR and DLC
        CMPI    r1, 0x80
        BCS     re1r            ; remote frame: no data field
        SHL     r1, 2           ; 8 x DLC
        ADDI    r1, 14          ; + 15 CRC bits - 1: 0 at the last CRC bit (the parity of the count continues)
re1s:   MOV     r3, r0
        ADDI    r3, 1
        ANDI    r3, 0x1F        ; 5 equal bits (00000 or 11111) give 1 or 0 here
        CMPI    r3, 2
        BCS     rb2             ; not 5 equal bits: a data bit follows; else the stuff bit (rbs2)
rbs2:   WAIT    RAWS, ANY, r3, TO, CT ; a stuff bit: into the history only
        BEC     r2q
        IOR     r3, PINS
        ANDI    r3, 1
        TADD    BT + SP
        SHL     r0, 1
        OR      r0, r3
        JMP     rb2             ; the bit after a stuff bit is never a stuff bit
re1r:   LDI     r1, 14
        JMP     re1s
rc1:    TADD    40              ; hand-over to thread 3 at T + 40 (the second OUT needs a lead of 4)
        OUT     BIT, r3
        OUT     BITS, r1        ; bit 0 of the count changes with each destuffed bit
        TADD    BT + SP - 40    ; timeout of the next RAWS edge
        SHL     r2, 1           ; C = the word mark
        OR      r2, r3
        BCC     rh1
        PUSH.NB r2              ; 16 destuffed bits (12 in the first word)
        LDI     r2, 1
rh1:    SHL     r0, 1
        OR      r0, r3
        MOV     r3, r0
        ADDI    r3, 1
        ANDI    r3, 0x1F
        CMPI    r3, 2
        BCS     rb1             ; not 5 equal bits
rbs1:   WAIT    RAWS, ANY, r3, TO, CT ; a stuff bit
        BEC     r2q
        IOR     r3, PINS
        ANDI    r3, 1
        TADD    BT + SP
        SHL     r0, 1
        OR      r0, r3
        JMP     rb1
; the data and CRC bits
rb2:    WAIT    RAWS, ANY, r3, TO, CT
        BEC     r2q
        IOR     r3, PINS
        ANDI    r3, 1
        DJNZ    r1, rc2         ; the last CRC bit falls through
lastf:  TADD    36              ; the last CRC bit: LAST at T + 36 is seen through the 7-cycle filter of uio[6]
        OUT     LAST, 1         ; at T + 44, before thread 3 reads it (T + 48 at the earliest); the strobe at T + 40
        OUT     BIT, r3, 4
        OUT     BITS, r1, 4     ; level 0: the frame leaves the strobe at 0
        SHL     r0, 1           ; the history with the last CRC bit: 5 equal bits at the end of the CRC sequence
        OR      r0, r3          ; mean a stuff bit before the CRC delimiter (Part A page 22: stuffing covers SOF
        MOV     r1, r0          ; to the CRC sequence), so the ACK slot is one bit later
        ADDI    r1, 1
        ANDI    r1, 0x1F
        CMPI    r1, 2           ; C = 0: 5 equal bits
        TADD    40              ; T + 76: BIT becomes the flag for thread 3's second read (at T + 96 or later)
        BCS     lnst
        OUT     BIT, 1          ; a stuff bit follows
        JMP     lfw
lnst:   OUT     BIT, 0
lfw:    SHL     r2, 1
        OR      r2, r3
        BCC     lf1
        PUSH.NB r2
        LDI     r2, 1
lf1:    PUSH.NB r2              ; the last destuffed bits under the mark
        TADD    60              ; T + 136
        OUT     LAST, 0         ; cleared after thread 3 has read it, long before the next frame
        JMP     r2q
rc2:    TADD    40
        OUT     BIT, r3
        OUT     BITS, r1
        TADD    BT + SP - 40
        SHL     r2, 1
        OR      r2, r3
        BCC     rh2
        PUSH.NB r2
        LDI     r2, 1
rh2:    SHL     r0, 1
        OR      r0, r3
        MOV     r3, r0
        ADDI    r3, 1
        ANDI    r3, 0x1F
        CMPI    r3, 2
        BCS     rb2
        JMP     rbs2

; ----- thread 3: CRC-15 and ACK. r0 three bit times (the frame-end timeout), r1 CRC_RG(14:0) in bits
; 15 to 1, r2 the pins of the bit (BIT, LAST, TXING), r3 temporary. 17 slots per bit; the ACK OUT is the
; 19th instruction after the WAIT on the strobe of the last CRC bit completes (SP + 143 to 146 cycles into
; that bit; the CRC step of a matching frame never takes the xor path at the last bit).
rx3:    TNOW    8
        OUT     TXB, 1          ; released
        LDI     r0, BT
        MOV     r3, r0
        ADD     r0, r3
        ADD     r0, r3          ; 3 BT: no BITS edge for 3 bit times (a stuff bit makes 2) = the frame ended
r3q:    LDI     r1, 0
        WAIT    BITS, RISE, r3, CT ; idle: the SOF strobe is a rise (a fall is thread 2's reset after a frame
        JMP     r3bb            ; that ended by timeout); no timeout
r3b:    TADD    r0
        WAIT    BITS, ANY, r3, TO, CT
        BEC     r3q
r3bb:   IOR     r2, PINS        ; BIT = uio[3], LAST = uio[6], TXING = uio[7]
        MOV     r3, r2
        ANDI    r3, 8
        IOW     r3, FLAGS       ; E = the bit
        ROR     r2, 7           ; C = LAST; TXING now in bit 0
        BCS     lastb
        SHL     r1, 1           ; C = CRC_RG(14)
        BES     q1
        BCC     r3b             ; bit 0, CRC_RG(14) 0: no xor
        JMP     q2
q1:     BCS     r3b             ; bit 1, CRC_RG(14) 1: no xor
q2:     ROR     r1, 8
        XORI    r1, 0x8B        ; xor 4599hex in bits 15 to 1 (8B32hex)
        ROR     r1, 8
        XORI    r1, 0x32
        JMP     r3b
lastb:  SHL     r1, 1           ; the last CRC bit: the same step, then Z = the CRC matches
        BES     lq1
        BCC     lq3
        JMP     lq2
lq1:    BCS     lq3
lq2:    ROR     r1, 8
        XORI    r1, 0x8B
        ROR     r1, 8
        XORI    r1, 0x32
lq3:    BNE     r3na            ; CRC error: no ACK (Z from XORI or SHL)
        ROR     r2, 1           ; C = TXING
        BCS     r3na            ; thread 0 sends this frame
        IOR     r2, PINS        ; BIT is now thread 2's flag (set at the strobe + 36, read here at + 53 or later):
        ANDI    r2, 8           ; 1 = a stuff bit follows the last CRC bit, the ACK slot is one bit later
        BEQ     lack
        TADD    BT
lack:   TADD    BT + BT - SP - 66 ; T = start of the ACK slot (this edge is SP + 66 cycles into the last CRC bit)
        OUT     TXB, 0          ; ACK slot
        TADD    BT
        OUT     TXB, 1          ; released at the ACK delimiter
r3na:   PUSH.NB r1              ; CRC word: 0 = the CRC matches
        JMP     r3q
TN:     .word   0

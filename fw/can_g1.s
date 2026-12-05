; fw/can_g1.s - CAN 2.0A node (standard format) on the general serial line unit, one thread (thread 0).
;
; What it does:
;   The unit (helper select 0, I/O ports 16 to 31) does the bit level: NRZ at the bit time, bit stuffing after
;   five equal bits, CRC-15 made and checked, the start of frame, the end of frame from the DLC field, the bit
;   monitor that reports a lost arbitration or a bit error, the time stamp of the end of frame. The thread does
;   the frame level: it takes frames from the host, starts them at the end of the intermission, reads the ACK
;   slot of its own frame, sends a frame again after a lost arbitration, acknowledges a correct frame of another
;   node in its ACK slot, and gives the host the words and the flags of every received frame.
;   Pins (host configuration): TXA of the unit (signal 0) on one uio pin, wired to the TXD input of a CAN
;   transceiver; the transceiver's RXD output on the input that the configuration table's SEL word names.
;   The unit's configuration (26 words) is a table in the data memory at CFGT, written by the host before START:
;   index 0 (MODE with the receiver off) to 24 in order, then at CFGT + 25 the MODE word with the receiver on.
;   The thread writes them at the start, so the program has no constant of the line coding; the numbers in this
;   file are the CAN 2.0A frame times at 60 cycles a bit (1 Mbit/s at 60 MHz): the ACK slot, the intermission.
;   Bosch CAN Specification 2.0 Part A: frame (pages 11 to 14), interframe space (19), stuffing (22), bit
;   monitoring and arbitration (23), bit timing (27 to 30).
;
; Host words to thread 0, one frame at a time (the next after the result word of the previous one):
;   1. (words << 8) | bits in the last word (1 to 15; 16 as 0).
;   2. the words: SOF, identifier, RTR, IDE, r0, DLC, data, the first bit on the line in bit 0 of the first word
;      (no stuff bits, no CRC: the unit adds them).
; Words from thread 0, in pairs (tag, value):
;   1, w   a word of a received frame of another node (the destuffed bits after the SOF, the CRC bits included)
;   2, f   the unit's STATUS at the end of that frame: bit 6 CRC correct, 8 stuff error, 9 a word was lost,
;          1 the ACK was armed late; the host gets the frame length from the DLC in the words
;   3, r   the result of the own frame: 0 acknowledged, 1 not acknowledged, 2 arbitration lost (the frame is sent
;          again after the winner's frame; no host action), 3 bit error (the frame is dropped); bit 4 set when the
;          unit's TXLATE flag was set at the end of the frame (the start time had a lead under 4 cycles and the
;          frame started 4 cycles after the write; the frame itself is complete, docs/helpers.md TXTIME)
;   The host must take the words at least as fast as they come (two a frame word, every 16 bits of the line, and
;   up to four at the end of a frame); a full FIFO holds the thread.
;
; Times (cycles; the time stamp t of the end of frame is the receiver's decision point of the last CRC bit, which
; sees the bus a loop delay late):
;   ACK of another node's frame: a frame of one dominant bit at t + 68 (the ACK slot of the sender begins about
;   t + 58 at its pins; the bit is armed within 60 cycles of t: see the loop at bf). The ACK word is put in the
;   transmit buffer at the start of the frame, so only the start time is written at the end. The receiver is
;   switched off right after the arming (about t + 65), before the own ACK edge comes back to it (t + 69 plus the
;   loop delay), and on again at t + 200, in the ACK delimiter.
;   Own frame: measured in the chip (test_rt1_can_g1_chip, the other node at -0.5 % and +0.5 %), the other
;   node's ACK bit is on the bus from t + 57 to t + 117 and reaches the receiver 2 cycles plus the loop delay
;   later (t + 68 to t + 128 at a 9-cycle loop). The receiver is switched off within 55 cycles of t (the 8-slot
;   loop bo2 finds the end of frame within 47), before that edge; the ACK slot is read on the line (LINE bit 2)
;   at t + 105 to t + 108 (TWAIT to t + 100, the read in the next slot); the receiver is on again at t + 200. A
;   first version read the line after the receiver-off writes, 114 to 134 cycles after t, and missed the ACK of
;   the -0.5 % node at a 9-cycle loop. A frame of this node starts at t + 768 of the last end of frame (inside the third bit of the
;   intermission, 10 cycles before its end), or 300 cycles after the host's words when the bus has been idle
;   longer. A frame of another node that starts first makes the thread withdraw its armed frame and plan it
;   again after that frame; a start within the same 16 cycles is an arbitration, decided by the unit's bit
;   monitor.
; Limits: no error frames, overload frames or error counters (as fw/can.s); a frame of another node that starts
;   while this node's start is armed (the ARMT = 200 cycles before the planned start) is received, this node's frame
;   waits; the own frame is not reported back as words.

        .equ U, 16
        .equ TXDATA, U+0
        .equ RXDATA, U+1
        .equ USTAT, U+2
        .equ TXCTRL, U+4
        .equ TXTIME, U+5
        .equ RXINFO, U+6
        .equ TSTAMP, U+10
        .equ ULINE, U+11
        .equ CFGADR, U+12
        .equ CFGDAT, U+13
        .equ TXLAST, U+14

        .equ FBUF, 512           ; data memory: TXCTRL word, word count, up to 6 frame words
        .equ CFGT, 576           ; data memory: the 26 configuration words (see the header)
        .equ ACKT, 68            ; ACK bit start after the end-of-frame stamp
        .equ ACKRD, 100          ; ACK slot read of the own frame after its stamp
        .equ RXOFFT, 200         ; receiver off after an end of frame
        .equ ARMT, 200           ; the own frame is armed this long before its start: the arm code is about 33 slots
                                 ; (132 cycles) for a 3-word frame, so the TXTIME write keeps a lead of 60 cycles or
                                 ; more (with 140 the lead was 4 to 8 cycles and the unit set TXLATE: the frame started
                                 ; 4 cycles after the write, test_rt1_can_g1_chip_arb)

        .org 0
start:  NOW  r1
        ST   r1, LEOP            ; the "last end of frame" is the start: the first frame waits an intermission
        LDI  r0, 0
        IOW  r0, CFGADR
        LDI  r3, CFGT
        LDI  r2, 25
cf1:    LDX  r0, [r3]
        IOW  r0, CFGDAT          ; index 0 (receiver off) first, then 1 to 24; CFGADR steps by itself
        ADDI r3, 1
        DJNZ r2, cf1
        LDI  r0, 0
        NOT  r0, r0
        IOW  r0, USTAT           ; every flag cleared
        LDI  r0, 0
        ST   r0, TXST
        ST   r0, FLEFT
        IOW  r0, CFGADR
        LDX  r0, [r3]            ; CFGT + 25: MODE with the receiver on
        IOW  r0, CFGDAT

; ---- idle: the bus is free, or the own frame is armed. r0, r1, r3 temporary.
idle:   IOR  r0, USTAT
        MOV  r1, r0
        ANDI r1, 0x10            ; RXSOP: a frame begins
        BNE  sop
        PULL.NB r1
        BES  hostw
        LD   r1, TXST
        CMPI r1, 1
        BNE  iage
        LD   r1, TXAT            ; a frame is planned: wait until ARMT cycles before its start
        ADDI r1, -ARMT
        TSET r1
        TWAIT
        JMP  arm
iage:   NOW  r0
        LD   r1, LEOP
        SUB  r0, r1
        SHR  r0, 10
        BEQ  idle
        NOW  r1                  ; the last end of frame is more than 1,024 cycles back: keep it inside the 16-bit horizon
        ADDI r1, -512
        ADDI r1, -512
        ST   r1, LEOP
        JMP  idle

; ---- a frame from the host: r1 = (words << 8) | bits in the last word
hostw:  MOV  r0, r1
        ANDI r0, 31
        ORI  r0, 0x20            ; TXCTRL: bits in the last word, CRC appended by the unit
        LDI  r3, FBUF
        STX  r0, [r3]
        SHR  r1, 8               ; words
        ADDI r3, 1
        STX  r1, [r3]
hw1:    PULL r0
        ADDI r3, 1
        STX  r0, [r3]
        ADDI r1, -1
        BNE  hw1
        LDI  r0, 1
        ST   r0, TXST            ; planned
        LD   r1, LEOP
        ADDI r1, 384
        ADDI r1, 384             ; the end of the intermission after the last frame
        NOW  r0
        MOV  r3, r1
        SUB  r3, r0
        BMI  hw2                 ; already past: the bus is idle
        ST   r1, TXAT
        JMP  idle
hw2:    ADDI r0, 300
        ST   r0, TXAT
        JMP  idle

; ---- the own frame goes into the transmit buffer and its start time is armed
arm:    IOR  r0, USTAT
        MOV  r1, r0
        ANDI r1, 0x10
        BNE  sop                 ; a frame of another node began meanwhile: this one stays planned
        LDI  r1, 1
        SHL  r1, 10
        IOW  r1, TXCTRL          ; the transmit buffer emptied
        LDI  r3, FBUF
        LDX  r0, [r3]
        IOW  r0, TXCTRL          ; bits in the last word, CRC on
        ADDI r3, 1
        LDX  r1, [r3]            ; words left
        ADDI r3, 1
        LDX  r0, [r3]
        CMPI r1, 1
        BEQ  a_one
        IOW  r0, TXDATA
        ADDI r1, -1
        ADDI r3, 1
        LDX  r0, [r3]
        CMPI r1, 1
        BEQ  a_one
        IOW  r0, TXDATA          ; two words in the buffer; the rest is fed while the frame runs
        ADDI r1, -1
        JMP  a_time
a_one:  IOW  r0, TXLAST
        LDI  r1, 0
a_time: ST   r1, FLEFT
        ST   r3, FPTR
        LD   r1, TXAT
        IOW  r1, TXTIME
        LDI  r1, 2
        ST   r1, TXST            ; armed
        JMP  idle

; ---- a frame begins on the bus: the own one (the transmit state says so) or another node's
sop:    LDI  r1, 0x10
        IOW  r1, USTAT           ; RXSOP cleared
        LD   r1, TXST
        CMPI r1, 2
        BNE  s_for
        IOR  r1, TXCTRL
        ANDI r1, 15
        CMPI r1, 2
        BCS  s_own               ; transmit state 2 or 3: the own frame is on the bus
        IOR  r1, USTAT
        SHR  r1, 13              ; ARBLOST or BITERR: the own frame started and has stopped already (the SOF is
        BEQ  s_wd                ; found up to about 100 cycles late; a loss at identifier bit 10 comes at 124)
s_own:  LDI  r1, 3
        ST   r1, TXST            ; the own frame is on the bus
        LDI  r2, CFGT
        LDX  r3, [r2]            ; r3 = MODE with the receiver off, written at the end of the frame
        JMP  bo
s_wd:   LDI  r1, 5
        SHL  r1, 8
        IOW  r1, TXCTRL          ; the armed start is aborted and the buffer emptied
        LDI  r1, 1
        ST   r1, TXST            ; planned again, after this frame
s_for:  LDI  r1, 1
        IOW  r1, TXCTRL          ; the ACK: a frame of one bit without CRC ...
        LDI  r1, 0
        IOW  r1, TXLAST          ; ... the dominant bit, in the buffer before the end of the frame
bf0:    LDI  r2, 0x40            ; CRCA_OK, for the test at the end of the frame
        LDI  r0, CFGT
        LDX  r3, [r0]            ; r3 = MODE with the receiver off, written at the end of the frame

; ---- a frame of another node on the bus. The end of frame is found within 16 cycles and the ACK start is
; written within 60 cycles of the stamp (IOR, MOV, ANDI, BEQ, ANDI, BNE, TST, BEQ, IOR, ADDI, IOW: 11 slots
; after the IOR that misses the flag by one cycle).
bf:     IOR  r0, USTAT
        MOV  r1, r0
        ANDI r1, 0x28            ; RXEOP, RXWORD
        BEQ  bf
        ANDI r1, 0x20
        BNE  ef
        IOR  r1, RXDATA
        LDI  r0, 1
        PUSH r0
        PUSH r1                  ; 1, word
        JMP  bf

; ---- the own frame on the bus. r2 temporary, r3 = MODE with the receiver off. While words are left, the loop
; feeds the transmit buffer (the frame cannot end before its last word is in the buffer); then the 8-slot loop
; bo2 finds the end of frame within 47 cycles and e_own switches the receiver off within 55, before the ACK edge
; comes back (t + 68 at a 9-cycle loop). The own frame's words come back through the receiver and are not read
; here: the receive buffer overflows (RXOVER, cleared at e_clr) and e_drain empties it.
bo:     IOR  r0, USTAT
        MOV  r1, r0
        SHR  r1, 13              ; ARBLOST (bit 0), BITERR (bit 1)
        BNE  h_ab
        LD   r1, FLEFT
        CMPI r1, 0
        BEQ  bo2
        IOR  r0, TXDATA          ; free words in the transmit buffer
        CMPI r0, 0
        BEQ  bo
        LD   r2, FPTR
        ADDI r2, 1
        LDX  r0, [r2]
        ST   r2, FPTR
        ADDI r1, -1
        ST   r1, FLEFT
        BEQ  bo_last
        IOW  r0, TXDATA
        JMP  bo
bo_last: IOW r0, TXLAST
        JMP  bo
bo2:    IOR  r0, USTAT
        MOV  r1, r0
        ANDI r1, 0x20            ; RXEOP: the own frame has ended at the receiver
        BNE  e_own
        MOV  r1, r0
        SHR  r1, 13              ; ARBLOST, BITERR
        BNE  h_ab
        JMP  bo2

; ---- arbitration lost or bit error: the frame on the bus is another node's from here on
h_ab:   LDI  r0, 0x60
        SHL  r0, 8
        IOW  r0, USTAT           ; ARBLOST and BITERR cleared
        LDI  r0, 1
        SHL  r0, 10
        IOW  r0, TXCTRL          ; the own words leave the buffer
        LDI  r0, 1
        IOW  r0, TXCTRL
        LDI  r0, 0
        IOW  r0, TXLAST          ; the ACK word for the frame on the bus
        LDI  r0, 3
        PUSH r0
        ANDI r1, 1
        BEQ  h_bit
        LDI  r1, 2
        PUSH r1                  ; 3, 2: arbitration lost
        LDI  r1, 1
        ST   r1, TXST            ; planned again, after the winner's frame
        JMP  bf0
h_bit:  LDI  r1, 3
        PUSH r1                  ; 3, 3: bit error, the frame is dropped
        LDI  r1, 0
        ST   r1, TXST
        JMP  bf0

; ---- end of another node's frame: the ACK decision first
ef:     TST  r0, r2              ; CRCA_OK
        BEQ  e_noack
        IOR  r1, TSTAMP
        ADDI r1, ACKT
        IOW  r1, TXTIME          ; the ACK bit is armed for the ACK slot
        LDI  r1, 0
        IOW  r1, CFGADR
        IOW  r3, CFGDAT          ; receiver off, before the own ACK edge comes back (t + 69 plus the loop delay)
        MOV  r1, r0
        SHR  r1, 8
        ANDI r1, 1               ; STUFFERR
        BEQ  e_rest
        LDI  r1, 1
        SHL  r1, 8
        IOW  r1, TXCTRL          ; a stuff error: the armed ACK is withdrawn ...
        JMP  e_flush
e_noack: LDI r1, 0
        IOW  r1, CFGADR
        IOW  r3, CFGDAT          ; receiver off
e_flush: LDI r1, 1
        SHL  r1, 10
        IOW  r1, TXCTRL          ; ... and the ACK word leaves the buffer
e_rest: LDI  r3, 0               ; another node's frame: its words and flags go to the host
        IOR  r1, TSTAMP
        ST   r1, LEOP
        JMP  e_drain

; ---- end of the own frame: the ACK slot is read on the line
e_own:  LDI  r0, 0
        IOW  r0, CFGADR
        IOW  r3, CFGDAT          ; receiver off, before the ACK edge comes back (t + 68 at a 9-cycle loop)
        LDI  r3, 1               ; own frame: its words are not reported
        IOR  r1, TSTAMP
        ST   r1, LEOP
        TSET r1
        TADD ACKRD
        TWAIT                    ; t + 100; the read in the next slot, t + 105 to t + 108, is inside the ACK slot
        IOR  r1, ULINE
        SHR  r1, 2
        ANDI r1, 1               ; DIN: 0 = dominant = acknowledged
        IOR  r0, USTAT
        ANDI r0, 2               ; TXLATE: the frame started late
        SHL  r0, 3
        OR   r1, r0              ; result bit 4
        LDI  r0, 3
        PUSH r0
        PUSH r1                  ; 3, 0 acknowledged; 3, 1 not acknowledged; bit 4 started late
        LDI  r0, 0
        ST   r0, TXST

; ---- the receive buffer is emptied, the flags reported and cleared, the receiver switched on again
e_drain: IOR r1, RXINFO
        SHR  r1, 5
        ANDI r1, 3               ; words in the receive buffer
        BEQ  e_st
        IOR  r1, RXDATA
        MOV  r3, r3
        BNE  e_drain             ; the own frame: not reported
        LDI  r0, 1
        PUSH r0
        PUSH r1
        JMP  e_drain
e_st:   MOV  r3, r3
        BNE  e_clr
        IOR  r1, USTAT
        LDI  r0, 2
        PUSH r0
        PUSH r1                  ; 2, flags of the frame
e_clr:  LDI  r1, 0x319
        SHL  r1, 5
        ORI  r1, 0x17
        IOW  r1, USTAT           ; 0x6337: TXDONE, TXLATE, TXUNDER, RXSOP, RXEOP, STUFFERR, RXOVER, ARBLOST and
                                 ; BITERR cleared (the last two as a safety net: a stale one stops the next own
                                 ; frame at once, as the first chip-level arbitration run showed)
        LD   r1, LEOP
        TSET r1
        TADD RXOFFT
        TWAIT                    ; the ACK delimiter has begun
        LDI  r1, 1
        IOW  r1, USTAT           ; TXDONE of the ACK frame
        LDI  r0, 0
        IOW  r0, CFGADR
        LDI  r2, CFGT+25
        LDX  r0, [r2]
        IOW  r0, CFGDAT          ; receiver on
        LD   r1, TXST
        CMPI r1, 1
        BNE  idle
        LD   r1, LEOP
        ADDI r1, 384
        ADDI r1, 384
        ST   r1, TXAT            ; the planned frame starts at the end of the intermission
        JMP  idle

TXST:   .word 0                  ; 0 none, 1 planned (in FBUF, start TXAT), 2 armed, 3 on the bus
TXAT:   .word 0
LEOP:   .word 0
FLEFT:  .word 0                  ; frame words not yet in the transmit buffer
FPTR:   .word 0                  ; data memory address of the last word put in

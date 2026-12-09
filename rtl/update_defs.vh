// update_defs.vh - shared constants for the 64-byte prompt replacement
// (audio update) + power-on version selection subsystem.
//
// Used by rtl/voice_update_ctrl.v, sim/voice_flash_model.v and
// sim/tb_update.v. The erase timing constants (24 work beats, min segment
// etc.) are reused from flash_defs.vh so the new flow literally follows the
// original erase timing contract.

`ifndef UPDATE_DEFS_VH
`define UPDATE_DEFS_VH

// ------------------------------------------------------------------
// Address map: the prompt + version-selection information for the whole
// update feature lives in exactly TWO 4 KiB NOR sectors (A/B banks).
//   sector A: 24'h000000 .. 24'h000FFF
//   sector B: 24'h001000 .. 24'h001FFF
// Each bank sector contains:
//   offset 0x00..0x3F : 64-byte prompt audio
//   offset 0x40       : one-byte version / selection record
// (the rest of the 4 KiB sector is unused).
// ------------------------------------------------------------------
`define VOICE_SEC_A_BASE   24'h000000
`define VOICE_SEC_B_BASE   24'h001000
`define VOICE_SECTOR_SIZE  4096
`define VOICE_SECTOR_MASK  24'h000FFF

`define VOICE_AUDIO_BYTES  64
`define VOICE_AUDIO_END    7'd63
`define VOICE_REC_OFF      8'h40   // version record byte offset in bank

// Version record encoding. A bank sector is erased (record location = 0xFF)
// before its new image is programmed, so the record byte can carry a plain
// generation number. The factory initial prompt is generation 1 in bank A;
// each of the at most two update rounds bumps the selected generation by one
// in the inactive bank, so the largest possible value is 3. Power-fail safe
// commit = the single record write, performed only after all 64 audio bytes
// have been written.
`define REC_ERASED         8'hFF
`define VER_INIT           8'd1
`define VER_ROUND1         8'd2
`define VER_ROUND2         8'd3

// ------------------------------------------------------------------
// Playback cadence: identical contract to the original controller
// (first sample at trial beat 8, then one every 4 beats; depth-4 FIFO).
// ------------------------------------------------------------------
`define U_SLOT0_CYCLE      8
`define U_SLOT_STEP        4
`define U_FIFO_DEPTH       4

// ------------------------------------------------------------------
// Testbench power-cycle scheduling (beats / CSV rows).
// ------------------------------------------------------------------
`define POWEROFF_LEN       6    // rows with rst=1 / pwr=0 per power cut
`define POST_TRIAL_GAP     24   // idle rows after trial done before next request
`define POST_ACK_CUT_DLY   3    // off=null: cut this many rows after the ack

// ------------------------------------------------------------------
// Controller phase encoding (ustatus CSV column). The state register itself
// is the phase; pulses are aligned to rows by the checker.
// ------------------------------------------------------------------
`define US_POR      4'd0   // reset / power-on entry
`define US_SEL_A    4'd1   // issue read of bank A version record
`define US_SEL_AC   4'd2   // capture bank A record
`define US_SEL_B    4'd3   // issue read of bank B version record
`define US_SEL_BC   4'd4   // capture bank B record
`define US_DECIDE   4'd5   // compare records, select bank, kick trial
`define US_PLAY     4'd6   // trial playback / ready idle; accepts upd_req
`define US_ERASE    4'd7   // erase target bank sector (original timing)
`define US_WRITE    4'd8   // stream 64 audio bytes, one write per beat
`define US_COMMIT   4'd9   // program the version record (activation write)
`define US_COM_WAIT 4'd10  // commit write lands; raise activate
`define US_ACT      4'd11  // raise the single success receipt
`define US_DONE     4'd12  // round complete; wait for power cut / reset

// ------------------------------------------------------------------
// TB scheduler phase encoding (sched_phase CSV column).
// ------------------------------------------------------------------
`define SP_TRIAL    3'd0   // waiting for the current trial playback to finish
`define SP_GAP      3'd1   // inter-round idle gap
`define SP_REQ      3'd2   // request pulse row
`define SP_RUN      3'd3   // update running; waiting for cut time / ack
`define SP_OUT      3'd4   // power-outage window (rst asserted)
`define SP_FINISH   3'd5   // all rounds done, tail before $finish

`endif

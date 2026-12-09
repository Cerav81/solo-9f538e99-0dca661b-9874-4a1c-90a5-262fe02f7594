// flash_defs.vh - shared cycle-level timing / state definitions.
// Single source of truth for the NOR flash cycle model and the controller.
// Included by rtl/nor_flash_ctrl.v, sim/nor_flash_model.v and sim/tb_nor.v.

`ifndef FLASH_DEFS_VH
`define FLASH_DEFS_VH

// Flash erase FSM states (flash_fstate / trace flash_state column).
`define FS_IDLE   3'd0  // idle: reads allowed, erase start accepted
`define FS_ERASE  3'd1  // erase accumulating work cycles: reads blocked
`define FS_SUSW   3'd2  // suspend transition (2 beats): reads blocked
`define FS_SUSP   3'd3  // erase suspended: reads allowed (1 byte/cycle)
`define FS_RESW   3'd4  // resume transition (2 beats): reads blocked
`define FS_DONE   3'd5  // reserved (completion is a one-cycle edone pulse + IDLE)

// Controller-facing erase phase (erase_status column).
`define ES_IDLE     3'd0  // no erase request in this round
`define ES_WAITFILL 3'd1  // request latched, prefetching before erase start
`define ES_ERASE    3'd2  // erase running (flash in FS_ERASE)
`define ES_SUSW     3'd3  // suspend requested, waiting for FS_SUSP
`define ES_SUSP     3'd4  // suspended, refill reads in progress
`define ES_RESW     3'd5  // resume requested, waiting for FS_ERASE
`define ES_DONE     3'd6  // erase complete, receipt issued

// Timing contract (beats / cycles).
`define SLOT0_CYCLE    8      // first output sample at beat 8
`define SLOT_STEP      4      // one sample every 4 beats
`define AUDIO_BYTES    64     // 64-byte prompt
`define FIFO_DEPTH     4      // read-ahead play buffer: at most 4 bytes
`define ERASE_REQ_LO   0      // erase request window
`define ERASE_REQ_HI   31
`define ACK_DEADLINE   64     // receipt within 64 beats of request
`define ERASE_WORK     24     // total accumulated erase work beats
`define MIN_SEG_WORK   4      // >=4 erase beats after start/resume before suspend
`define SUS_TICKS      2      // suspend transition length
`define RES_TICKS      2      // resume transition length

// Address map (24-bit byte addresses).
`define PROMPT_BASE      24'h000000  // 64-byte voice prompt lives here
`define LOG_SECTOR_BASE  24'h100000  // next log sector (4 KiB) erased in background
`define LOG_SECTOR_SIZE  4096

`endif

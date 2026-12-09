// nor_flash_ctrl.v
// Single-clock synthesizable NOR Flash controller for a shared prompt/log
// voice board.
//
//   * Playback starts at beat 0 (start pulse). First prompt byte is driven on
//     the sample bus at beat 8; one byte is then delivered every 4 beats.
//   * A 4-byte read-ahead FIFO decouples flash reads (1 byte/beat only while
//     the flash is idle or erase-suspended) from the fixed output cadence.
//   * An erase request may be pulsed at beats 0..31. The controller performs
//     the 24-work-beat sector erase in background, suspending/resuming the
//     flash as needed to refill the play FIFO. The completion receipt
//     (erase_ack, one cycle pulse) is raised only after the flash reports
//     erase done, and always within 64 beats of the request.
//   * Synchronous active-high rst cancels the round: playback and erase both
//     return to idle and no receipt is produced for a canceled erase.
//
// The flash cycle model (sim/nor_flash_model.v) implements the beat-accurate
// erase/suspend/resume rules. This module is written as fully synchronous
// RTL with every register assigned in one clocked block; Yosys synthesis is
// checked to contain no latches.

`timescale 1ns/1ps
`include "flash_defs.vh"

module nor_flash_ctrl (
  input  wire        clk,
  input  wire        rst,            // synchronous active-high reset
  input  wire        start,          // playback start pulse, beat 0
  input  wire        erase_req,       // one erase-request pulse at beat e in [0,31]

  // ---- NOR flash read port (cycle model returns rdata combinationally
  //      for the address presented this beat; the controller captures it at
  //      the next rising edge into the play FIFO) ----
  output reg  [23:0] flash_addr,
  output reg         flash_rd,
  input  wire [7:0]  flash_rdata,
  input  wire        flash_can_rd,   // model status: idle or suspended

  // ---- NOR flash erase command port (one-cycle pulses) ----
  output reg         flash_ers,
  output reg  [23:0] flash_ers_addr,
  output reg         flash_sus,
  output reg         flash_res,

  // ---- NOR flash erase status ----
  input  wire [2:0]  flash_state,     // FS_* from the model
  input  wire [5:0]  flash_ework,    // accumulated erase work beats (0..24)
  input  wire [5:0]  flash_segwork, // work beats in current start/resume segment
  input  wire        flash_edone,    // one-cycle erase-complete pulse

  // ---- Playback sample output ----
  output reg  [7:0]  sample_data,
  output reg         sample_valid,   // one-cycle pulse at each output slot
  output reg         play_done,       // all 64 samples delivered
  output reg         underrun,        // sticky: output slot with empty FIFO

  // ---- Erase receipt / status / trace ----
  output reg         erase_ack,       // exactly one pulse after erase completes
  output reg  [2:0]  erase_status,     // ES_* controller phase
  output wire [3:0]  fifo_level,      // current read-ahead FIFO fill (0..4)
  output reg  [9:0]  tick             // beat counter since start (row aligned)
);

  // ------------------------------------------------------------------
  // Play FIFO: depth `FIFO_DEPTH` (4) bytes, one read port (output slot)
  // and one write port (flash read return).
  // ------------------------------------------------------------------
  reg [7:0] fifo_mem [0:`FIFO_DEPTH-1];
  reg [1:0] fifo_head;
  reg [1:0] fifo_tail;
  reg [3:0] fifo_cnt;

  assign fifo_level = fifo_cnt;

  // ------------------------------------------------------------------
  // Playback / read pointers
  // ------------------------------------------------------------------
  reg        playing;
  reg [6:0]  out_idx;      // next sample index 0..63
  reg [6:0]  rd_issue;     // number of prompt addresses issued (0..64)

  // Erase manager phase.
  reg [2:0]  em;

  // Output slot for out_idx j lands on beat SLOT0 + SLOT_STEP*j = 8+4j.
  // Because `tick` is the post-edge register, at the edge that produces the
  // row-c sample the current tick value is c-1; hence compare to S_j-1.
  wire [9:0] slot_tick = 10'd7 + {3'b000, out_idx} * 10'd4;
  wire       slot_hit  = playing && !play_done && (tick == slot_tick);
  wire       slot_pop  = slot_hit && (fifo_cnt != 4'd0);

  // A read beat presented on the previous cycle returns its byte now.
  wire       cap_read  = flash_rd && flash_can_rd;
  // Accept the returned byte unless the FIFO is full with no simultaneous pop.
  wire       push_ok   = cap_read && ((fifo_cnt < `FIFO_DEPTH) || slot_pop);

  wire [3:0] cnt_after = fifo_cnt + {3'b000, push_ok} - {3'b000, slot_pop};

  // A newly presented read beat is legal only if the model state visible now
  // is read-allowed and no erase command pulse from the previous cycle is
  // still being consumed (that pulse would change the state this edge).
  wire       cmd_prev  = flash_ers || flash_sus || flash_res;
  wire       phase_rdy = (flash_state == `FS_IDLE) || (flash_state == `FS_SUSP);
  wire       issue_rd  = (rd_issue < `AUDIO_BYTES) && (cnt_after < `FIFO_DEPTH)
                         && phase_rdy && !cmd_prev && (playing || start);

  // Erase scheduling knobs (cycles / FIFO levels). The controller parks the
  // erase at a segment goal or when the prefetch buffer reaches the low-water
  // mark; the model itself enforces the >=4-work-beat minimum before accept.
  // A suspend is not started near the end of the 24-work budget so the final
  // segment runs straight to completion and the receipt keeps margin inside
  // the 64-beat deadline.
  localparam [5:0] SEG_GOAL_WORK = 6'd12;
  localparam [3:0] SUS_CNT_TH    = 4'd2;
  localparam [3:0] RESUME_FILL   = 4'd3;
  localparam [5:0] NEAR_END_EW   = 6'd20; // observed ework >= 20 -> finish

  integer k;
  initial begin
    for (k = 0; k < `FIFO_DEPTH; k = k + 1) fifo_mem[k] = 8'h00;
  end

  // ------------------------------------------------------------------
  // Single synchronous clocked block: all state + registered outputs.
  // ------------------------------------------------------------------
  always @(posedge clk) begin
    if (rst) begin
      playing       <= 1'b0;
      tick          <= 10'd0;
      out_idx       <= 7'd0;
      play_done     <= 1'b0;
      underrun      <= 1'b0;
      sample_data   <= 8'h00;
      sample_valid  <= 1'b0;

      fifo_head     <= 2'd0;
      fifo_tail     <= 2'd0;
      fifo_cnt      <= 4'd0;
      for (k = 0; k < `FIFO_DEPTH; k = k + 1) fifo_mem[k] <= 8'h00;

      flash_addr    <= `PROMPT_BASE;
      flash_rd      <= 1'b0;

      flash_ers     <= 1'b0;
      flash_ers_addr<= `LOG_SECTOR_BASE;
      flash_sus     <= 1'b0;
      flash_res     <= 1'b0;

      em            <= `ES_IDLE;
      erase_status  <= `ES_IDLE;
      erase_ack     <= 1'b0;

      rd_issue      <= 7'd0;
    end else begin
      // One-cycle pulse defaults.
      sample_valid <= 1'b0;
      erase_ack    <= 1'b0;
      flash_ers    <= 1'b0;
      flash_sus    <= 1'b0;
      flash_res    <= 1'b0;

      // ---------------- cycle counter / playback run ----------------
      if (start) begin
        playing <= 1'b1;
        tick    <= 10'd0;
      end else if (playing) begin
        tick <= tick + 10'd1;
      end

      // ---------------- output slot: pop FIFO and drive sample --------
      if (slot_hit) begin
        if (slot_pop) begin
          sample_data  <= fifo_mem[fifo_head];
          sample_valid <= 1'b1;
          fifo_head    <= fifo_head + 2'd1;
          out_idx      <= out_idx + 7'd1;
          if (out_idx == (`AUDIO_BYTES - 1)) play_done <= 1'b1;
        end else begin
          // Policy guarantees this never happens; flag it instead of
          // emitting a silent duplicate.
          underrun     <= 1'b1;
          sample_data  <= 8'h00;
          sample_valid <= 1'b1;
        end
      end

      // ---------------- FIFO write from flash read return -------------
      if (push_ok) begin
        fifo_mem[fifo_tail] <= flash_rdata;
        fifo_tail           <= fifo_tail + 2'd1;
      end
      fifo_cnt <= cnt_after;

      // ---------------- read stream issue for the next beat ------------
      if (issue_rd) begin
        flash_rd   <= 1'b1;
        flash_addr <= `PROMPT_BASE + {17'd0, rd_issue[5:0]};
        rd_issue   <= rd_issue + 7'd1;
      end else begin
        flash_rd <= 1'b0;
      end

      // ---------------- erase manager -----------------------------------
      case (em)
        `ES_IDLE: begin
          erase_status <= `ES_IDLE;
          // The erase request belongs to the current playback round: accept
          // it only while playback is active or on the cycle-0 start beat.
          // A request arriving after a synchronous reset (new round not
          // started) is ignored.
          if (erase_req && (playing || start)) em <= `ES_WAITFILL;
        end

        `ES_WAITFILL: begin
          erase_status <= `ES_WAITFILL;
          // Prefetch the 4-byte play buffer before parking the flash in
          // erase mode, so the fixed first-sample cadence is not disturbed
          // even when the request arrives on beat 0 together with start.
          // Use cnt_after so a push landing on this edge counts immediately.
          if (cnt_after >= `FIFO_DEPTH) begin
            flash_ers      <= 1'b1;
            flash_ers_addr <= `LOG_SECTOR_BASE;
            em             <= `ES_ERASE;
          end
        end

        `ES_ERASE: begin
          erase_status <= `ES_ERASE;
          if (flash_edone) begin
            // Flash finished all 24 work beats: issue the single receipt.
            erase_ack    <= 1'b1;
            erase_status <= `ES_DONE;
            em           <= `ES_DONE;
          end else if (flash_state == `FS_SUSW) begin
            em <= `ES_SUSW;
          end else if (flash_state == `FS_RESW) begin
            em <= `ES_RESW;
          end else if (flash_state == `FS_SUSP) begin
            em <= `ES_SUSP;
          end else if (flash_state == `FS_ERASE) begin
            // Park the erase to refill the play FIFO. The model independently
            // enforces the >=4-work-beat minimum before accepting suspend.
            // The low-water guard is the correctness valve; the segment goal
            // keeps episodes few; the near-end gate avoids a pointless final
            // suspend that would push the receipt past the deadline.
            if (flash_segwork >= `MIN_SEG_WORK &&
                flash_ework < NEAR_END_EW &&
                (fifo_cnt <= SUS_CNT_TH || flash_segwork >= SEG_GOAL_WORK)) begin
              flash_sus <= 1'b1;
              em        <= `ES_SUSW;
            end
          end
        end

        `ES_SUSW: begin
          erase_status <= `ES_SUSW;
          if (flash_state == `FS_SUSP) em <= `ES_SUSP;
        end

        `ES_SUSP: begin
          erase_status <= `ES_SUSP;
          // Read stream refills the FIFO in the suspended window; resume
          // once RESUME_FILL bytes are buffered (the low-water guard in the
          // next segment parks again before any underrun).
          if (fifo_cnt >= RESUME_FILL) begin
            flash_res <= 1'b1;
            em        <= `ES_RESW;
          end
        end

        `ES_RESW: begin
          erase_status <= `ES_RESW;
          if (flash_state == `FS_ERASE) em <= `ES_ERASE;
        end

        `ES_DONE: begin
          erase_status <= `ES_DONE;
        end

        default: begin
          em           <= `ES_IDLE;
          erase_status <= `ES_IDLE;
        end
      endcase
    end
  end
endmodule

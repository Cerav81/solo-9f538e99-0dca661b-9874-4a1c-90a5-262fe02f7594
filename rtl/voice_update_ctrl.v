// voice_update_ctrl.v
// Synthesizable, latch-free controller for the 64-byte prompt replacement
// feature with A/B bank version selection across power cycles.
//
// Memory plan (at most two 4 KiB sectors, see update_defs.vh):
//   bank A @ 0x000000 : audio[64] @0x00..0x3F, version record @0x40
//   bank B @ 0x001000 : same layout
//
// Power-on sequence (every reset / power restoration):
//   1. read both one-byte version records (one flash read per beat);
//   2. select the bank with the highest valid (non-0xFF) generation number;
//   3. raise `ready` and start the trial playback of that bank's complete
//      64-byte prompt: first sample at trial beat 8, one every 4 beats,
//      through a depth-4 read-ahead FIFO (at most 4 bytes pending);
//   4. stay ready in US_PLAY until the maintenance host pulses `upd_req`.
//
// Update round (request arrives while powered, playback stopped):
//   1. target the inactive bank, generation = selected generation + 1;
//   2. erase the target 4 KiB sector using the same beat-accurate erase
//      timing as nor_flash_ctrl (24 accumulated work beats, model enforces
//      the rest of the shared timing contract);
//   3. program the 64 audio bytes in order, at most one byte per beat via
//      the flash write port (NOR 1->0 programming is enforced by the model);
//   4. program the one-byte version record -- this single write is the
//      atomic ACTIVATION/commit point; only after it lands does the
//      controller pulse `activate` and then exactly one `update_ack`;
//   5. sit in US_DONE until the testbench cuts power (or a synchronous
//      reset arrives). A cut before the commit write leaves the old bank as
//      the only valid complete prompt; a cut after it makes the new bank
//      the highest-generation selection on the next power-on.
//
// Everything is synchronous to clk with a synchronous active-high rst; all
// registers are assigned in one clocked always block. Yosys synthesis is
// checked for zero latches (synth/voice_update.ys).

`timescale 1ns/1ps
`include "flash_defs.vh"
`include "update_defs.vh"

module voice_update_ctrl (
  input  wire        clk,
  input  wire        rst,            // synchronous active-high power-on reset

  // ---- maintenance host update stream ----
  input  wire        upd_req,        // one-cycle update request pulse
  input  wire        host_valid,     // host audio byte valid
  input  wire [7:0]  host_data,      // host audio byte (one per accepted beat)
  output wire        host_ready,     // controller accepts a byte this beat

  // ---- NOR flash read port (cycle model returns rdata combinationally) ----
  output reg  [23:0] flash_addr,
  output reg         flash_rd,
  input  wire [7:0]  flash_rdata,
  input  wire        flash_can_rd,

  // ---- NOR flash erase command port (one-cycle pulses) ----
  output reg         flash_ers,
  output reg  [23:0] flash_ers_addr,

  // ---- NOR flash byte-program port (one byte per beat) ----
  output reg         flash_wr,
  output reg  [23:0] flash_waddr,
  output reg  [7:0]  flash_wdata,

  // ---- flash erase status ----
  input  wire        flash_edone,    // one-cycle erase-complete pulse

  // ---- trial playback sample output (same cadence/FIFO as the original) ----
  output reg  [7:0]  sample_data,
  output reg         sample_valid,   // one-cycle pulse at each output slot
  output reg         play_done,      // all 64 trial samples delivered
  output reg         underrun,       // sticky: output slot with empty FIFO
  output wire [3:0]  fifo_level,     // read-ahead FIFO fill (0..4)
  output reg  [9:0]  tick,           // beat counter since trial kick

  // ---- power-on selection / update event outputs ----
  output reg         ready,          // selection complete, controller ready
  output reg         ready_ev,       // one-cycle pulse when ready rises
  output reg         trial_start,    // one-cycle pulse at trial local beat 0
  output reg  [1:0]  sel_bank,       // 0=A (0x000000), 1=B (0x001000)
  output reg  [7:0]  sel_gen,        // selected version record value
  output reg         activate,       // one-cycle pulse: new version effective
  output reg         update_ack,     // exactly one success receipt per round
  output reg  [3:0]  upd_status,     // US_* controller phase
  output reg  [6:0]  wr_count        // audio bytes programmed this round (0..64)
);

  // ==================================================================
  // Play FIFO: depth 4 bytes, one pop port (output slot), one push port
  // (flash read return during trial playback).
  // ==================================================================
  reg [7:0] fifo_mem [0:`U_FIFO_DEPTH-1];
  reg [1:0] fifo_head;
  reg [1:0] fifo_tail;
  reg [3:0] fifo_cnt;

  assign fifo_level = fifo_cnt;

  reg        playing;
  reg [6:0]  out_idx;       // next sample index 0..63
  reg [6:0]  rd_issue;      // prompt addresses issued this trial (0..64)

  // Selection record captures.
  reg [7:0]  sel_rec_a;
  reg [7:0]  sel_rec_b;

  // Update round bookkeeping.
  reg [3:0]  us;            // US_* phase
  reg [1:0]  target_bank;   // bank being updated
  reg [7:0]  new_ver;        // version record to program
  reg [6:0]  widx;          // audio byte index being programmed (0..63)

  wire [23:0] sel_base = sel_bank[0] ? `VOICE_SEC_B_BASE : `VOICE_SEC_A_BASE;
  wire [23:0] tgt_base = target_bank[0] ? `VOICE_SEC_B_BASE : `VOICE_SEC_A_BASE;

  assign host_ready = (us == `US_WRITE);

  // Output slot for sample j lands on trial beat 8+4j. The post-edge tick is
  // c at row c, so at the edge producing row S_j the current tick is S_j-1.
  wire [9:0] slot_tick = 10'd7 + {3'b000, out_idx} * 10'd4;
  wire       slot_hit  = playing && !play_done && (tick == slot_tick);
  wire       slot_pop  = slot_hit && (fifo_cnt != 4'd0);

  // A read beat presented on the previous cycle returns its byte now.
  wire       cap_read  = flash_rd && flash_can_rd;
  // Only trial-playback reads fill the audio FIFO; selection-record reads
  // are captured separately.
  wire       audio_read_phase = (us == `US_PLAY);
  wire       push_ok   = cap_read && audio_read_phase &&
                         ((fifo_cnt < `U_FIFO_DEPTH) || slot_pop);

  wire [3:0] cnt_after = fifo_cnt + {3'b000, push_ok} - {3'b000, slot_pop};

  // Issue the next consecutive audio address while the FIFO has room and
  // the model reports the flash as read-allowed (IDLE or erase-suspended).
  // No erase command is ever in flight during US_PLAY.
  wire       issue_rd  = audio_read_phase && (rd_issue < `VOICE_AUDIO_BYTES)
                         && (cnt_after < `U_FIFO_DEPTH) && flash_can_rd;

  integer k;
  initial begin
    for (k = 0; k < `U_FIFO_DEPTH; k = k + 1) fifo_mem[k] = 8'h00;
  end

  // ==================================================================
  // Single synchronous clocked block: all state + registered outputs.
  // ==================================================================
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
      for (k = 0; k < `U_FIFO_DEPTH; k = k + 1) fifo_mem[k] <= 8'h00;

      flash_addr    <= `VOICE_SEC_A_BASE;
      flash_rd      <= 1'b0;
      flash_ers     <= 1'b0;
      flash_ers_addr<= `VOICE_SEC_A_BASE;
      flash_wr      <= 1'b0;
      flash_waddr   <= `VOICE_SEC_A_BASE;
      flash_wdata   <= 8'h00;

      sel_rec_a     <= `REC_ERASED;
      sel_rec_b     <= `REC_ERASED;
      sel_bank      <= 2'd0;
      sel_gen       <= `REC_ERASED;
      ready         <= 1'b0;
      ready_ev      <= 1'b0;
      trial_start   <= 1'b0;
      activate      <= 1'b0;
      update_ack    <= 1'b0;

      us            <= `US_POR;
      upd_status    <= `US_POR;
      target_bank   <= 2'd0;
      new_ver       <= `VER_INIT;
      widx          <= 7'd0;
      wr_count      <= 7'd0;
    end else begin
      // One-cycle pulse defaults.
      sample_valid <= 1'b0;
      ready_ev     <= 1'b0;
      trial_start  <= 1'b0;
      activate     <= 1'b0;
      update_ack   <= 1'b0;
      flash_rd     <= 1'b0;
      flash_ers    <= 1'b0;
      flash_wr     <= 1'b0;

      upd_status   <= us;  // status column shows the phase being executed

      // ---------------- trial cycle counter / kick --------------------
      if (us == `US_DECIDE) begin
        // Power-on selection finished this edge: local trial beat 0.
        playing     <= 1'b1;
        tick        <= 10'd0;
        trial_start <= 1'b1;
      end else if (playing) begin
        tick        <= tick + 10'd1;
      end

      // ---------------- output slot: pop FIFO and drive sample --------
      if (slot_hit) begin
        if (slot_pop) begin
          sample_data  <= fifo_mem[fifo_head];
          sample_valid <= 1'b1;
          fifo_head    <= fifo_head + 2'd1;
          out_idx      <= out_idx + 7'd1;
          if (out_idx == (`VOICE_AUDIO_BYTES - 1)) play_done <= 1'b1;
        end else begin
          // Policy guarantees this never happens; flag it rather than emit
          // a silent duplicate.
          underrun     <= 1'b1;
          sample_data  <= 8'h00;
          sample_valid <= 1'b1;
        end
      end

      // ---------------- FIFO write from audio read return -------------
      if (push_ok) begin
        fifo_mem[fifo_tail] <= flash_rdata;
        fifo_tail           <= fifo_tail + 2'd1;
      end
      fifo_cnt <= cnt_after;

      // ---------------- read address stream mux -----------------------
      if (us == `US_SEL_A) begin
        flash_rd   <= 1'b1;
        flash_addr <= `VOICE_SEC_A_BASE + `VOICE_REC_OFF;
      end else if (us == `US_SEL_B) begin
        flash_rd   <= 1'b1;
        flash_addr <= `VOICE_SEC_B_BASE + `VOICE_REC_OFF;
      end else if (issue_rd) begin
        flash_rd   <= 1'b1;
        flash_addr <= sel_base + {17'd0, rd_issue[5:0]};
        rd_issue   <= rd_issue + 7'd1;
      end

      // ---------------- selection record captures ----------------------
      if (us == `US_SEL_AC && cap_read)
        sel_rec_a <= flash_rdata;
      if (us == `US_SEL_BC && cap_read)
        sel_rec_b <= flash_rdata;

      // ---------------- update / selection phase machine ---------------
      case (us)
        `US_POR: begin
          us <= `US_SEL_A;
        end

        `US_SEL_A: begin
          us <= `US_SEL_AC;
        end

        `US_SEL_AC: begin
          us <= `US_SEL_B;
        end

        `US_SEL_B: begin
          us <= `US_SEL_BC;
        end

        `US_SEL_BC: begin
          us <= `US_DECIDE;
        end

        `US_DECIDE: begin
          // Choose the valid bank with the highest generation record.
          if (sel_rec_a != `REC_ERASED && sel_rec_b != `REC_ERASED) begin
            if (sel_rec_b > sel_rec_a) begin
              sel_bank <= 2'd1;
              sel_gen  <= sel_rec_b;
            end else begin
              sel_bank <= 2'd0;
              sel_gen  <= sel_rec_a;
            end
          end else if (sel_rec_b != `REC_ERASED) begin
            sel_bank <= 2'd1;
            sel_gen  <= sel_rec_b;
          end else begin
            // Factory initial image: bank A is the committed baseline.
            sel_bank <= 2'd0;
            sel_gen  <= (sel_rec_a != `REC_ERASED) ? sel_rec_a : `VER_INIT;
          end
          ready    <= 1'b1;
          ready_ev <= 1'b1;
          out_idx  <= 7'd0;
          rd_issue <= 7'd0;
          us       <= `US_PLAY;
        end

        `US_PLAY: begin
          // A maintenance request starts one replacement round against the
          // inactive bank. Playback has finished (the TB only requests after
          // the trial); the slot engine is gated to this phase for reads.
          if (upd_req) begin
            target_bank    <= sel_bank ^ 2'd1;
            new_ver        <= sel_gen + 8'd1;
            widx           <= 7'd0;
            wr_count       <= 7'd0;
            flash_ers      <= 1'b1;
            flash_ers_addr <= (sel_bank ^ 2'd1) ? `VOICE_SEC_B_BASE
                                                : `VOICE_SEC_A_BASE;
            us             <= `US_ERASE;
          end
        end

        `US_ERASE: begin
          // The flash model runs the shared 24-work-beat erase timing and
          // pulses flash_edone for one row. The DUT observes it one row
          // after the pulse is registered (standard command convention).
          if (flash_edone) begin
            us <= `US_WRITE;
          end
        end

        `US_WRITE: begin
          // Standard valid/ready handshake: the TB host source keeps the
          // next byte on host_data; exactly one flash write is issued per
          // accepted beat, hence at most one byte per cycle.
          if (host_valid && host_ready) begin
            flash_wr    <= 1'b1;
            flash_waddr <= tgt_base + {17'd0, widx[5:0]};
            flash_wdata <= host_data;
            widx        <= widx + 7'd1;
            wr_count    <= widx + 7'd1;
            if (widx == (`VOICE_AUDIO_BYTES - 1))
              us <= `US_COMMIT;
          end
        end

        `US_COMMIT: begin
          // All 64 audio bytes are programmed; the record write is the
          // atomic activation/commit of the new version.
          flash_wr    <= 1'b1;
          flash_waddr <= tgt_base + `VOICE_REC_OFF;
          flash_wdata <= new_ver;
          us          <= `US_COM_WAIT;
        end

        `US_COM_WAIT: begin
          // The record write pulse from the previous row is sampled by the
          // flash model at this edge and becomes persistent now. Raise the
          // activation event in the same settled row.
          activate <= 1'b1;
          us       <= `US_ACT;
        end

        `US_ACT: begin
          // Exactly one success receipt, strictly after activation.
          update_ack <= 1'b1;
          us         <= `US_DONE;
        end

        `US_DONE: begin
          // Wait for the testbench power cut / next reset. No further
          // commands are issued; the completed image persists in flash.
        end

        default: begin
          us <= `US_POR;
        end
      endcase
    end
  end
endmodule

// tb_update.v - cycle-accurate testbench for voice_update_ctrl +
// voice_flash_model. One compiled binary drives the whole lifecycle:
//
//   initial power-on  -> select bank A (factory initial audio) -> trial play
//   round 1           -> upd_req with upd1.hex bytes; optional power cut at
//                         req+OFF1 (OFF1=-1: cut after the success receipt)
//                       -> power-outage window -> power-on A/B selection ->
//                          trial play of the selected complete prompt
//   round 2 (optional)-> same with upd2.hex / OFF2 -> reboot -> trial
//
// Scenario via vvp plusargs (per-case working directory):
//   +ROUNDS=<0..2>     number of update rounds (default 2)
//   +OFF1=<n|-1>       power-off beat offset after round-1 request; -1 =
//                      cut after the success receipt (default -1)
//   +OFF2=<n|-1>       same for round 2 (default -1)
//   +MAX_CYC=<n>       hard last cycle row (default 2000)
//
// Files (written by app/update_runner.py):
//   initial_image.hex : 8192 tokens = sector A (audio[64] @0, rec @0x40=01,
//                       rest FF) + sector B (all FF), loaded into flash mem
//   upd1.hex / upd2.hex: 64 bytes each, loaded into the TB host source memory
//
// Cycle coordinate matches tb_nor.v: after the initial 2-edge reset, the
// first operational rising edge is cycle 0; row c is sampled #1 after edge
// c and holds settled post-edge register state. A power cut is an
// SP_POWEROFF_LEN-row synchronous reset window with pwr=0.

`include "flash_defs.vh"
`include "update_defs.vh"
`timescale 1ns/1ps

module tb_update;
  reg clk = 1'b0;
  always #5 clk = ~clk; // 10 ns period

  reg rst     = 1'b1;
  reg pwr     = 1'b1;
  reg upd_req = 1'b0;
  reg src_kick = 1'b0;

  integer rounds  = 2;
  integer off1    = -1;
  integer off2    = -1;
  integer max_cyc = 2000;
  integer prc;

  integer fd;
  integer c;
  integer si;

  // ---- TB scheduler state ----
  integer phase;        // SP_*
  integer rnd;          // round currently in flight / awaited (0 = initial)
  integer cur_off;      // offset of the current round
  integer req_q;        // request row of the current round
  integer cut_p;        // absolute cut row (-1 = not scheduled)
  integer gap_left;
  integer tail_left;

  // ---- Host update byte source memory (round1 @0..63, round2 @64..127) ----
  reg [7:0] upd_mem [0:127];
  reg [7:0] host_data;
  reg       host_valid;
  reg       src_active;
  integer   src_idx;
  integer   src_round;

  // ---- monitors ----
  integer mon_samples   = 0;
  integer mon_acks      = 0;
  integer mon_acts      = 0;
  integer mon_edones    = 0;
  integer mon_ers       = 0;
  integer mon_wrs       = 0;
  integer mon_rd        = 0;
  integer mon_read_viol = 0;
  integer mon_underrun  = 0;
  integer sample_cyc [0:255];
  reg [7:0] sample_val [0:255];

  // ---- DUT / model wires ----
  wire [23:0] w_addr;
  wire        w_rd;
  wire [7:0]  w_rdata;
  wire        w_can_rd;
  wire        w_ers;
  wire [23:0] w_ers_addr;
  wire        w_sus = 1'b0;
  wire        w_res = 1'b0;
  wire        w_wr;
  wire [23:0] w_waddr;
  wire [7:0]  w_wdata;
  wire [2:0]  w_fstate;
  wire [5:0]  w_ework;
  wire [5:0]  w_segwork;
  wire [1:0]  w_trcnt;
  wire        w_edone;
  wire [23:0] w_erased_addr;
  wire [7:0]  w_sample_data;
  wire        w_sample_valid;
  wire        w_play_done;
  wire        w_underrun;
  wire [3:0]  w_fifo_level;
  wire [9:0]  w_tick;
  wire        w_host_ready;
  wire        w_ready;
  wire        w_ready_ev;
  wire        w_trial_start;
  wire [1:0]  w_sel_bank;
  wire [7:0]  w_sel_gen;
  wire        w_activate;
  wire        w_update_ack;
  wire [3:0]  w_ustatus;
  wire [6:0]  w_wr_count;

  voice_update_ctrl dut (
    .clk          (clk),
    .rst          (rst),
    .upd_req      (upd_req),
    .host_valid   (host_valid),
    .host_data    (host_data),
    .host_ready   (w_host_ready),
    .flash_addr   (w_addr),
    .flash_rd     (w_rd),
    .flash_rdata  (w_rdata),
    .flash_can_rd (w_can_rd),
    .flash_ers    (w_ers),
    .flash_ers_addr(w_ers_addr),
    .flash_wr     (w_wr),
    .flash_waddr  (w_waddr),
    .flash_wdata  (w_wdata),
    .flash_edone  (w_edone),
    .sample_data  (w_sample_data),
    .sample_valid (w_sample_valid),
    .play_done    (w_play_done),
    .underrun     (w_underrun),
    .fifo_level   (w_fifo_level),
    .tick         (w_tick),
    .ready        (w_ready),
    .ready_ev     (w_ready_ev),
    .trial_start  (w_trial_start),
    .sel_bank     (w_sel_bank),
    .sel_gen      (w_sel_gen),
    .activate     (w_activate),
    .update_ack   (w_update_ack),
    .upd_status   (w_ustatus),
    .wr_count     (w_wr_count)
  );

  voice_flash_model u_flash (
    .clk         (clk),
    .rst         (rst),
    .rd          (w_rd),
    .addr        (w_addr),
    .rdata       (w_rdata),
    .can_rd      (w_can_rd),
    .ers         (w_ers),
    .ers_addr    (w_ers_addr),
    .sus         (w_sus),
    .res         (w_res),
    .wr          (w_wr),
    .waddr       (w_waddr),
    .wdata       (w_wdata),
    .fstate      (w_fstate),
    .ework       (w_ework),
    .segwork     (w_segwork),
    .trcnt       (w_trcnt),
    .edone       (w_edone),
    .erased_addr (w_erased_addr)
  );

  // ------------------------------------------------------------------
  // Host byte source: standard valid/ready stream. The driver kicks one
  // round with src_kick + src_round; this block advances one byte per
  // handshake and holds the last byte until consumed.
  // ------------------------------------------------------------------
  always @(posedge clk) begin
    if (rst) begin
      host_valid <= 1'b0;
      host_data  <= 8'hFF;
      src_active <= 1'b0;
      src_idx    <= 0;
    end else if (src_kick) begin
      src_active <= 1'b1;
      src_idx    <= 0;
      host_data  <= upd_mem[src_round * 64];
      host_valid <= 1'b1;
    end else if (src_active && host_valid && w_host_ready) begin
      if (src_idx == 63) begin
        host_valid <= 1'b0;
        src_active <= 1'b0;
      end else begin
        src_idx   <= src_idx + 1;
        host_data <= upd_mem[src_round * 64 + src_idx + 1];
      end
    end
  end

  // ------------------------------------------------------------------
  // Row writer: stable CSV contract for app/update_checker.py.
  // ------------------------------------------------------------------
  task dump_row;
    input integer cyc;
    begin
      // Exactly 38 conversions, one per header column; addresses/bytes hex.
      $fwrite(fd,
        "%0d,%0d,%0d,%0d,%0d,%0d,%0d,%02h,%0d,%06h,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%06h,%02h,%0d,%06h,%02h,%0d,%0d,%0d,%02h,%0d,%0d,%0d,%0d,%02h,%0d,%0d,%0d,%0d,%0d,%0d,%0d\n",
        cyc, pwr, rst, phase, upd_req, host_valid, w_host_ready, host_data,
        w_ers, w_ers_addr, w_sus, w_res, w_edone, w_fstate, w_ework, w_segwork,
        w_wr, w_waddr, w_wdata,
        w_rd, w_addr, w_rdata, w_can_rd,
        w_ustatus, w_sel_bank, w_sel_gen, w_ready, w_ready_ev, w_trial_start,
        w_fifo_level, w_sample_data, w_sample_valid, w_play_done, w_underrun,
        w_tick, w_activate, w_update_ack, w_wr_count);
    end
  endtask

  task print_summary;
    integer i;
    begin
      $display("TB_UPDATE_SUMMARY rounds=%0d off1=%0d off2=%0d last_cycle=%0d samples=%0d acks=%0d activates=%0d edones=%0d ers=%0d writes=%0d reads=%0d read_viol=%0d underrun=%0d",
               rounds, off1, off2, c, mon_samples, mon_acks, mon_acts,
               mon_edones, mon_ers, mon_wrs, mon_rd, mon_read_viol, mon_underrun);
      for (i = 0; i < mon_samples && i < 256; i = i + 1)
        $display("TB_U_SAMPLE idx=%0d cycle=%0d data=%02h", i, sample_cyc[i], sample_val[i]);
      $display("TB_UPDATE_DONE");
    end
  endtask

  task finish_sim;
    begin
      $fclose(fd);
      print_summary;
      $finish(0);
    end
  endtask

  // ------------------------------------------------------------------
  // Stimulus for cycle cyc, driven at the negedge before the cycle edge.
  // Cut/outage starts are decided here so the cut row itself has rst=1.
  // ------------------------------------------------------------------
  task drive_cycle;
    input integer cyc;
    begin
      // Defaults.
      rst      = 1'b0;
      pwr      = 1'b1;
      upd_req  = 1'b0;
      src_kick = 1'b0;

      if (phase == `SP_OUT) begin
        rst = 1'b1;
        pwr = 1'b0;
      end else if (phase == `SP_REQ) begin
        upd_req  = 1'b1;
        src_kick = 1'b1;
        src_round = rnd - 1;
        req_q    = cyc;
        if (cur_off == 0) begin
          // Power cut on the very request beat: reset wins over the request.
          cut_p = cyc;
          phase = `SP_OUT;
          rst   = 1'b1;
          pwr   = 1'b0;
        end
      end else if (phase == `SP_RUN) begin
        if (cut_p >= 0 && cyc == cut_p) begin
          cut_p = cyc;
          phase = `SP_OUT;
          rst   = 1'b1;
          pwr   = 1'b0;
        end
      end
    end
  endtask

  // ------------------------------------------------------------------
  // Scheduler advance after the row has been sampled (#1 post-edge).
  // ------------------------------------------------------------------
  task after_row;
    input integer cyc;
    begin
      case (phase)
        `SP_REQ: begin
          // Request row sampled; the round update is now running.
          phase = `SP_RUN;
          if (cur_off >= 0)
            cut_p = req_q + cur_off;
          else
            cut_p = -1; // schedule after the receipt
        end

        `SP_RUN: begin
          // No explicit offset: cut a few rows after the single success ack.
          if (cur_off < 0 && w_update_ack === 1'b1) begin
            cut_p = cyc + `POST_ACK_CUT_DLY;
          end
        end

        `SP_OUT: begin
          if (cyc >= cut_p + `POWEROFF_LEN - 1)
            phase = `SP_TRIAL; // rst deasserts next row -> power-on select
        end

        `SP_TRIAL: begin
          if (w_play_done === 1'b1) begin
            if (rnd < rounds) begin
              rnd      = rnd + 1;
              cur_off  = (rnd == 1) ? off1 : off2;
              gap_left = `POST_TRIAL_GAP;
              phase    = `SP_GAP;
            end else begin
              phase     = `SP_FINISH;
              tail_left = 24;
            end
          end
        end

        `SP_GAP: begin
          gap_left = gap_left - 1;
          if (gap_left <= 0)
            phase = `SP_REQ;
        end

        `SP_FINISH: begin
          tail_left = tail_left - 1;
          if (tail_left <= 0)
            finish_sim;
        end

        default: ;
      endcase
    end
  endtask

  // ------------------------------------------------------------------
  // Main scenario driver.
  // ------------------------------------------------------------------
  initial begin
    prc = $value$plusargs("ROUNDS=%d", rounds);
    if (prc == 0) rounds = 2;
    prc = $value$plusargs("OFF1=%d", off1);
    if (prc == 0) off1 = -1;
    prc = $value$plusargs("OFF2=%d", off2);
    if (prc == 0) off2 = -1;
    prc = $value$plusargs("MAX_CYC=%d", max_cyc);
    if (prc == 0) max_cyc = 2000;

    // Initial two-sector flash image + per-round host audio.
    $readmemh("initial_image.hex", u_flash.mem, 0,
              `VOICE_SEC_A_BASE + `VOICE_SECTOR_SIZE*2 - 1);
    $readmemh("upd1.hex", upd_mem, 0, 63);
    $readmemh("upd2.hex", upd_mem, 64, 127);

    fd = $fopen("trace.csv", "w");
    if (fd == 0) begin
      $display("TB_FATAL cannot open trace.csv");
      $finish(2);
    end
    $fwrite(fd,
      "cycle,pwr,rst,sched_phase,upd_req,host_valid,host_ready,host_data,ers,ers_addr,sus,res,edone,fstate,ework,segwork,wr,waddr,wdata,rd,addr,rdata,can_rd,ustatus,sel_bank,sel_gen,ready,ready_ev,trial_start,fifo_level,sample_data,sample_valid,play_done,underrun,tick,activate,update_ack,wr_count\n");

    // Initial synchronous reset: two rising edges with rst asserted.
    repeat (2) @(posedge clk);
    @(negedge clk);
    rst = 1'b0;

    // Start in the initial power-on trial session (rnd=0).
    phase    = `SP_TRIAL;
    rnd      = 0;
    cur_off  = -1;
    req_q    = -1;
    cut_p    = -1;
    gap_left = 0;
    tail_left= 0;
    src_round = 0;
    src_idx  = 0;

    for (c = 0; c <= max_cyc; c = c + 1) begin
      drive_cycle(c);
      @(posedge clk);
      #1;
      dump_row(c);

      // Protocol monitoring (counts / sample capture).
      if (w_sample_valid === 1'b1 && mon_samples < 256) begin
        sample_cyc[mon_samples] = c;
        sample_val[mon_samples] = w_sample_data;
      end
      if (w_sample_valid === 1'b1) mon_samples = mon_samples + 1;
      if (w_update_ack === 1'b1) mon_acks = mon_acks + 1;
      if (w_activate   === 1'b1) mon_acts = mon_acts + 1;
      if (w_edone      === 1'b1) mon_edones = mon_edones + 1;
      if (w_ers        === 1'b1) mon_ers = mon_ers + 1;
      if (w_wr         === 1'b1) mon_wrs = mon_wrs + 1;
      if (w_rd         === 1'b1) mon_rd = mon_rd + 1;
      if (w_rd === 1'b1 &&
          !(w_fstate == `FS_IDLE || w_fstate == `FS_SUSP))
        mon_read_viol = mon_read_viol + 1;
      if (w_underrun === 1'b1) mon_underrun = mon_underrun + 1;

      after_row(c);
      @(negedge clk);
    end

    // Reached MAX_CYC without the scheduler finishing: emit what we have.
    $fclose(fd);
    print_summary;
    $finish(0);
  end
endmodule

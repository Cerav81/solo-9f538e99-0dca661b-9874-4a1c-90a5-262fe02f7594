// tb_nor.v - cycle-accurate testbench for nor_flash_ctrl + nor_flash_model.
//
// Scenario is selected at runtime via vvp plusargs (one compiled binary for
// the whole matrix). The runner executes vvp with a per-case working
// directory containing audio.hex; the trace is written to trace.csv there.
//   +ERASE_CYC=<e>   erase-request beat in [0,31] (default 0)
//   +RESET_CYC=<r>   optional one-cycle synchronous reset beat (default -1)
//   +MAX_CYC=<n>     last cycle row to dump (default 300)
//
// Cycle coordinate: after a 2-beat initial synchronous reset, the first
// operational rising edge is labelled cycle 0; stimulus for cycle c is driven
// at the preceding negedge and CSV row c is sampled #1 after edge c, i.e. the
// settled post-edge state. This matches "start at beat 0, first sample at
// beat 8".

`include "flash_defs.vh"
`timescale 1ns/1ps

module tb_nor;
  reg clk = 1'b0;
  always #5 clk = ~clk; // 10 ns period

  reg         rst       = 1'b1;
  reg         start     = 1'b0;
  reg         erase_req = 1'b0;

  integer     erase_cyc = 0;
  integer     reset_cyc = -1;
  integer     max_cyc   = 300;

  integer     fd;
  integer     c;
  integer     prc;

  // Protocol monitors (stdout summary; the Python checker does the full audit).
  integer     mon_samples    = 0;
  integer     mon_acks        = 0;
  integer     mon_edones      = 0;
  integer     mon_read_viol  = 0;
  integer     mon_underrun    = 0;
  integer     sample_cyc [0:63];
  reg [7:0]   sample_val [0:63];
  integer     si;

  // ---- wires between DUT and model (declared before instantiation) ----
  wire [23:0] w_addr;
  wire        w_rd;
  wire [7:0]  w_rdata;
  wire        w_can_rd;
  wire        w_ers;
  wire [23:0] w_ers_addr;
  wire        w_sus;
  wire        w_res;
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
  wire        w_erase_ack;
  wire [2:0]  w_erase_status;
  wire [3:0]  w_fifo_level;
  wire [9:0]  w_tick;

  nor_flash_ctrl dut (
    .clk            (clk),
    .rst            (rst),
    .start          (start),
    .erase_req      (erase_req),
    .flash_addr     (w_addr),
    .flash_rd       (w_rd),
    .flash_rdata    (w_rdata),
    .flash_can_rd   (w_can_rd),
    .flash_ers      (w_ers),
    .flash_ers_addr (w_ers_addr),
    .flash_sus      (w_sus),
    .flash_res      (w_res),
    .flash_state    (w_fstate),
    .flash_ework    (w_ework),
    .flash_segwork  (w_segwork),
    .flash_edone    (w_edone),
    .sample_data    (w_sample_data),
    .sample_valid   (w_sample_valid),
    .play_done      (w_play_done),
    .underrun       (w_underrun),
    .erase_ack      (w_erase_ack),
    .erase_status   (w_erase_status),
    .fifo_level     (w_fifo_level),
    .tick           (w_tick)
  );

  nor_flash_model u_flash (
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
    .fstate      (w_fstate),
    .ework       (w_ework),
    .segwork     (w_segwork),
    .trcnt       (w_trcnt),
    .edone       (w_edone),
    .erased_addr (w_erased_addr)
  );

  // ------------------------------------------------------------------
  // Per-cycle protocol monitor.
  // ------------------------------------------------------------------
  always @(posedge clk) begin
    #1;
    if (w_sample_valid && mon_samples < 64) begin
      sample_cyc[mon_samples] = c;
      sample_val[mon_samples] = w_sample_data;
    end
    if (w_sample_valid) mon_samples = mon_samples + 1;
    if (w_erase_ack)   mon_acks = mon_acks + 1;
    if (w_edone)       mon_edones = mon_edones + 1;
    if (w_rd && !(w_fstate == `FS_IDLE || w_fstate == `FS_SUSP))
      mon_read_viol = mon_read_viol + 1;
    if (w_underrun) mon_underrun = mon_underrun + 1;
  end

  // ------------------------------------------------------------------
  // Row writer. Column order is the stable CSV contract for app/parser.
  // ------------------------------------------------------------------
  task dump_row;
    input integer cyc;
    begin
      $fwrite(fd,
        "%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0h,%02h,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%02h,%0d,%0d,%0d,%0d,%0d,%0d,%0h\n",
        cyc, rst, start, erase_req,
        w_ers, w_sus, w_res, w_rd, w_addr, w_rdata,
        w_fstate, w_ework, w_segwork, w_trcnt, w_edone,
        w_erase_status, w_fifo_level, w_sample_data, w_sample_valid,
        w_erase_ack, w_play_done, w_underrun, w_tick, dut.rd_issue,
        w_ers_addr);
    end
  endtask

  // ------------------------------------------------------------------
  // Main scenario driver.
  // ------------------------------------------------------------------
  initial begin
    prc = $value$plusargs("ERASE_CYC=%d", erase_cyc);
    if (prc == 0) erase_cyc = 0;
    prc = $value$plusargs("RESET_CYC=%d", reset_cyc);
    if (prc == 0) reset_cyc = -1;
    prc = $value$plusargs("MAX_CYC=%d", max_cyc);
    if (prc == 0) max_cyc = 300;

    // Load the 64 prompt bytes at PROMPT_BASE (model mem index 0).
    $readmemh("audio.hex", u_flash.mem, 0, `AUDIO_BYTES - 1);

    fd = $fopen("trace.csv", "w");
    if (fd == 0) begin
      $display("TB_FATAL cannot open trace.csv");
      $finish(2);
    end
    $fwrite(fd,
      "cycle,rst,start,erase_req,ers,sus,res,rd,addr,rdata,fstate,ework,segwork,trcnt,edone,estatus,fifo_level,sample_data,sample_valid,erase_ack,play_done,underrun,tick,rd_issue,ers_addr\n");

    // Initial synchronous reset: two rising edges with rst asserted.
    repeat (2) @(posedge clk);
    @(negedge clk);
    rst = 1'b0;

    // ---- cycle 0: playback start (same-beat erase req / reset allowed)
    start     = 1'b1;
    erase_req = (erase_cyc == 0) ? 1'b1 : 1'b0;
    rst       = (reset_cyc == 0) ? 1'b1 : 1'b0;
    c = 0;
    @(posedge clk);
    #1;
    dump_row(c);
    @(negedge clk);
    start = 1'b0;

    // ---- cycles 1..max_cyc
    for (c = 1; c <= max_cyc; c = c + 1) begin
      erase_req = (c == erase_cyc) ? 1'b1 : 1'b0;
      rst       = (c == reset_cyc) ? 1'b1 : 1'b0;
      @(posedge clk);
      #1;
      dump_row(c);
      @(negedge clk);
      rst = 1'b0;
    end

    $fclose(fd);

    $display("TB_SUMMARY erase_cyc=%0d reset_cyc=%0d samples=%0d acks=%0d edones=%0d read_viol=%0d underrun_flags=%0d",
             erase_cyc, reset_cyc, mon_samples, mon_acks, mon_edones,
             mon_read_viol, mon_underrun);
    for (si = 0; si < mon_samples && si < 64; si = si + 1)
      $display("TB_SAMPLE idx=%0d cycle=%0d data=%02h", si, sample_cyc[si], sample_val[si]);
    $display("TB_DONE");
    $finish(0);
  end
endmodule

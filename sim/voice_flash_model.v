// voice_flash_model.v
// Beat-accurate behavioral NOR Flash model for the prompt-replacement
// (A/B bank) flow. NOT synthesised -- voice_update_ctrl.v is the RTL.
//
// It reuses the exact erase timing contract of nor_flash_model.v
// (flash_defs.vh): 24 accumulated erase work beats, >=4 work beats per
// start/resume segment before suspend is accepted, 2-beat suspend/resume
// transitions with reads blocked, one-cycle edone pulse and sector fill 0xFF.
//
// Added for the replacement feature:
//   * byte-program port `wr/waddr/wdata`: at most one write command per beat
//     (the controller issues at most one pulse per row); NOR programming can
//     only clear bits, so the stored byte becomes old & wdata;
//   * two 4 KiB voice sectors at 0x000000 (bank A) and 0x001000 (bank B);
//   * the memory array persists across synchronous `rst` (power cut): rst
//     only returns the command FSM to IDLE. The testbench loads the initial
//     two-sector image (initial prompt + bank-A version record + 0xFF fill)
//     with $readmemh at time 0; completed erase/write results therefore survive
//     every power cycle inside one simulation run.

`timescale 1ns/1ps
`include "flash_defs.vh"
`include "update_defs.vh"

module voice_flash_model (
  input  wire        clk,
  input  wire        rst,

  // Read port: rdata combinational for the address presented this beat while
  // reads are allowed (IDLE or erase-suspended).
  input  wire        rd,
  input  wire [23:0] addr,
  output wire [7:0]  rdata,
  output wire        can_rd,

  // Erase command pulses.
  input  wire        ers,
  input  wire [23:0] ers_addr,
  input  wire        sus,
  input  wire        res,

  // Byte-program command (one byte per beat max).
  input  wire        wr,
  input  wire [23:0] waddr,
  input  wire [7:0]  wdata,

  // Status.
  output reg  [2:0]  fstate,
  output reg  [5:0]  ework,
  output reg  [5:0]  segwork,
  output reg  [1:0]  trcnt,
  output reg         edone,
  output reg  [23:0] erased_addr
);

  // 16 MiB byte array; only the two voice sectors (0x000000..0x001FFF) are
  // exercised and are fully covered by the TB $readmemh initial image.
  reg [7:0] mem [0:(1<<24)-1];
  integer   i;

  assign can_rd = (fstate == `FS_IDLE) || (fstate == `FS_SUSP);
  assign rdata  = (rd && can_rd) ? mem[addr] : 8'hFF;

  always @(posedge clk) begin
    if (rst) begin
      // Power loss / synchronous reset: command FSM and counters reset,
      // but `mem` (completed erase/program results) is retained.
      fstate      <= `FS_IDLE;
      ework       <= 6'd0;
      segwork     <= 4'd0;
      trcnt       <= 2'd0;
      edone       <= 1'b0;
      erased_addr <= 24'd0;
    end else begin
      edone <= 1'b0; // completion pulse lasts exactly one beat

      // Byte program: NOR 1->0 only. The write pulse presented on a CSV row
      // is sampled at this edge (same command convention as erase pulses).
      if (wr) begin
        mem[waddr] = mem[waddr] & wdata;
      end

      case (fstate)
        `FS_IDLE: begin
          if (ers) begin
            fstate       <= `FS_ERASE;
            ework        <= 6'd0;
            segwork      <= 4'd0;
            trcnt        <= 2'd0;
            erased_addr  <= ers_addr;
          end
        end

        `FS_ERASE: begin
          // Suspend is honoured only after >=4 work beats in this segment.
          if (sus && (segwork >= `MIN_SEG_WORK)) begin
            fstate <= `FS_SUSW;
            trcnt  <= `SUS_TICKS;
          end else if (ework + 6'd1 >= `ERASE_WORK) begin
            // Final work beat: erase complete after 24 accumulated beats.
            ework   <= `ERASE_WORK;
            segwork <= segwork + 4'd1;
            fstate  <= `FS_IDLE;
            edone   <= 1'b1;
            // Cycle model of the physical sector erase result.
            for (i = 0; i < `VOICE_SECTOR_SIZE; i = i + 1)
              mem[erased_addr + i] = 8'hFF;
          end else begin
            ework   <= ework + 6'd1;
            segwork <= segwork + 4'd1;
          end
        end

        `FS_SUSW: begin
          if (trcnt <= 2'd1) begin
            fstate <= `FS_SUSP;
            trcnt  <= 2'd0;
          end else begin
            trcnt <= trcnt - 2'd1;
          end
        end

        `FS_SUSP: begin
          if (res) begin
            fstate  <= `FS_RESW;
            trcnt   <= `RES_TICKS;
            segwork <= 4'd0;
          end
        end

        `FS_RESW: begin
          if (trcnt <= 2'd1) begin
            fstate <= `FS_ERASE;
            trcnt  <= 2'd0;
          end else begin
            trcnt <= trcnt - 2'd1;
          end
        end

        default: begin
          fstate <= `FS_IDLE;
        end
      endcase
    end
  end
endmodule

// nor_flash_model.v
// Beat-accurate behavioral model of the shared NOR flash used by the voice
// prompt board. NOT synthesised (the controller is the synthesizable RTL).
//
// Cycle rules (all counts in clock beats / rows of the testbench trace):
//   * When idle (FS_IDLE) or erase-suspended (FS_SUSP), one byte can be read
//     per beat: present addr/rd on a beat and rdata is the memory byte.
//   * Erase accumulates exactly ERASE_WORK (24) working beats total across
//     all active segments; completion pulses edone for one beat and returns
//     to FS_IDLE, filling the erased sector with 0xFF.
//   * After erase start or resume, at least MIN_SEG_WORK (4) erase work
//     beats must elapse before a suspend request is accepted.
//   * Suspend and resume each occupy SUS_TICKS / RES_TICKS (2) transition
//     beats (FS_SUSW / FS_RESW); no reads are accepted in those states (or
//     while FS_ERASE is active).
//   * Synchronous rst aborts everything and returns to FS_IDLE.

`timescale 1ns/1ps
`include "flash_defs.vh"

module nor_flash_model (
  input  wire        clk,
  input  wire        rst,

  // Read port: rdata is combinational for the address presented on this beat
  // while a read is allowed (one byte per beat).
  input  wire        rd,
  input  wire [23:0] addr,
  output wire [7:0]  rdata,
  output wire        can_rd,

  // Erase command pulses (sampled at the next rising edge).
  input  wire        ers,
  input  wire [23:0] ers_addr,
  input  wire        sus,
  input  wire        res,

  // Status (logged per beat).
  output reg  [2:0]  fstate,
  output reg  [5:0]  ework,      // total accumulated work beats (0..24)
  output reg  [5:0]  segwork,   // work beats since latest start/resume
  output reg  [1:0]  trcnt,     // remaining transition beats
  output reg         edone,     // one-cycle completion pulse
  output reg  [23:0] erased_addr
);

  // 16 MiB byte array (address width 24). Only the prompt area and the log
  // sector are exercised; the array itself is not bulk-initialized so that
  // the testbench $readmemh load cannot race a large initialisation loop.
  reg [7:0] mem [0:(1<<24)-1];
  integer   i;

  assign can_rd = (fstate == `FS_IDLE) || (fstate == `FS_SUSP);
  assign rdata  = (rd && can_rd) ? mem[addr] : 8'hFF;

  // The log sector starts erased (NOR erased state is 0xFF).
  initial begin
    for (i = 0; i < `LOG_SECTOR_SIZE; i = i + 1)
      mem[`LOG_SECTOR_BASE + i] = 8'hFF;
  end

  always @(posedge clk) begin
    if (rst) begin
      fstate      <= `FS_IDLE;
      ework       <= 6'd0;
      segwork     <= 4'd0;
      trcnt       <= 2'd0;
      edone       <= 1'b0;
      erased_addr <= 24'd0;
    end else begin
      edone <= 1'b0; // completion pulse lasts exactly one beat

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
            for (i = 0; i < `LOG_SECTOR_SIZE; i = i + 1)
              mem[erased_addr + i] = 8'hFF;
          end else begin
            // One erase working beat accumulates.
            ework   <= ework + 6'd1;
            segwork <= segwork + 4'd1;
          end
        end

        `FS_SUSW: begin
          // Suspend transition: exactly SUS_TICKS beats, reads blocked.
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
            segwork <= 4'd0; // min-4 rule restarts after resume
          end
        end

        `FS_RESW: begin
          // Resume transition: exactly RES_TICKS beats, reads blocked.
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

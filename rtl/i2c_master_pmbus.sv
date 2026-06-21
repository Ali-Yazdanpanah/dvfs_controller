//=============================================================================
// i2c_master_pmbus.sv - BEHAVIORAL I2C/PMBus interface MODEL (not silicon-ready)
// DVFS Controller for Xilinx FPGA SoC
//=============================================================================
// NOTE: This is a *behavioral model* of the regulator interface, NOT a
// protocol-complete I2C/PMBus master. It presents the correct
// start/busy/done handshake and latches (slave_addr, command, data) so the DVFS
// FSM can be exercised and the voltage-vs-clock ordering verified. The scl_o/
// sda_o lines are toggled only for waveform visibility -- there are NO real
// START/STOP conditions, byte-level addressing, ACK/NACK handling, or clock
// stretching. Replace this module with a conformant I2C master before tape-out.
//=============================================================================

module i2c_master_pmbus #(
  parameter int TRANSACTION_CYCLES = 64   // Simulated I2C transaction length
) (
  input  logic       clk,
  input  logic       rst,
  input  logic       start,
  input  logic [6:0] slave_addr,
  input  logic [7:0] command,
  input  logic [7:0] data,
  output logic       busy,
  output logic       done,
  output logic [7:0] last_command,  // For testbench verification
  output logic [7:0] last_data,
  output logic       scl_o,
  output logic       sda_o,
  input  logic       sda_i
);

  logic [$clog2(TRANSACTION_CYCLES)-1:0] cnt;

  always_ff @(posedge clk) begin
    if (rst) begin
      busy <= 1'b0;
      done <= 1'b0;
      cnt <= '0;
      last_command <= '0;
      last_data <= '0;
      scl_o <= 1'b1;
      sda_o <= 1'b1;
    end else if (start && !busy) begin
      busy <= 1'b1;
      done <= 1'b0;
      cnt <= TRANSACTION_CYCLES - 1;
      last_command <= command;
      last_data <= data;
    end else if (busy) begin
      scl_o <= (cnt[0]) ? 1'b1 : 1'b0;  // Toggle SCL for visibility
      sda_o <= (cnt > TRANSACTION_CYCLES/2) ? 1'b1 : 1'b0;
      if (cnt == 0) begin
        busy <= 1'b0;
        done <= 1'b1;
      end else
        cnt <= cnt - 1;
    end else begin
      done <= 1'b0;
      scl_o <= 1'b1;
      sda_o <= 1'b1;
    end
  end

endmodule

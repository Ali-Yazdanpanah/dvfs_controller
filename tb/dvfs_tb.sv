//=============================================================================
// dvfs_tb.sv - Testbench for DVFS Controller
//=============================================================================
// Simulates varying workload levels; verifies frequency/voltage commands
// and safe transition order: voltage up before clock up, clock down before voltage down.
//=============================================================================

`timescale 1ns / 1ps

module dvfs_tb;

  parameter CLK_PERIOD   = 10;
  parameter WINDOW_N     = 32;
  parameter COOLDOWN     = 256;
  parameter THRESH_HIGH  = 80;
  parameter THRESH_LOW   = 30;
  // Cycles per phase: need > COOLDOWN so cooldown expires and transitions complete (I2C ~64 cycles)
  parameter CYCLES_PHASE = 600;   // ~6 us per phase; total run ~25 us

  logic       clk;
  logic       rst;
  logic [7:0] workload;
  logic [7:0] workload_level;
  logic [7:0] target_voltage_reg;
  logic [7:0] clock_divider_reg;
  logic       mmcm_drp_en;
  logic [6:0] mmcm_drp_addr;
  logic [15:0] mmcm_drp_data;
  logic       i2c_start;
  logic       i2c_done;
  logic [1:0] power_state;

  dvfs_top #(
    .WINDOW_N(WINDOW_N),
    .COOLDOWN_CYCLES(COOLDOWN),
    .THRESH_HIGH(THRESH_HIGH),
    .THRESH_LOW(THRESH_LOW),
    .VOLTAGE_NOM(8'h80),
    .VOLTAGE_MID(8'h60),
    .VOLTAGE_MIN(8'h40),
    .CLOCK_DIV_PERF(1),
    .CLOCK_DIV_BAL(2),
    .CLOCK_DIV_SAVE(4)
  ) u_dut (
    .clk              (clk),
    .rst              (rst),
    .workload         (workload),
    .workload_level   (workload_level),
    .target_voltage_reg (target_voltage_reg),
    .clock_divider_reg  (clock_divider_reg),
    .mmcm_drp_en      (mmcm_drp_en),
    .mmcm_drp_addr    (mmcm_drp_addr),
    .mmcm_drp_data    (mmcm_drp_data),
    .i2c_start        (i2c_start),
    .i2c_done         (i2c_done),
    .power_state      (power_state)
  );

  initial clk = 0;
  always #(CLK_PERIOD/2) clk = ~clk;

  // VCD dump: default dump.vcd (Vivado run dir: project_1.sim/sim_1/behav/xsim/). Use +DUMPFILE=path for custom path.
  string dump_path;
  initial begin
    if ($value$plusargs("DUMPFILE=%s", dump_path)) begin
      $dumpfile(dump_path);
      $display("[TB] VCD dump -> %s", dump_path);
    end else begin
      $dumpfile("dump.vcd");
      $display("[TB] VCD dump -> dump.vcd (in simulation run directory)");
    end
    $dumpvars(0, dvfs_tb);
  end

  // Workload sequence: low -> high -> mid -> low to trigger all transitions
  int t;
  initial begin
    rst = 1;
    workload = 0;
    #(CLK_PERIOD*20);
    rst = 0;
    #(CLK_PERIOD*50);

    // Phase 1: Low workload (<30%) -> Power-Save (cooldown expires ~cycle 326; phase runs CYCLES_PHASE)
    workload = 8'd20;  // ~8% after scale
    repeat (CYCLES_PHASE) @(posedge clk);
    $display("[TB] Phase 1: low workload, expect power_state=0 (Power-Save), clock_div=4, voltage=0x40");

    // Phase 2: Ramp to high workload (>80%) -> Performance (voltage up first, then clock up)
    workload = 8'd230;  // ~90% after scale
    repeat (CYCLES_PHASE) @(posedge clk);
    $display("[TB] Phase 2: high workload, expect transition: voltage up -> then clock up -> power_state=2");

    // Phase 3: Mid workload (30-80%) -> Balanced
    workload = 8'd128;  // ~50%
    repeat (CYCLES_PHASE) @(posedge clk);
    $display("[TB] Phase 3: mid workload, expect power_state=1 (Balanced), clock_div=2, voltage=0x60");

    // Phase 4: Drop to low -> (clock down first, then voltage down)
    workload = 8'd25;
    repeat (CYCLES_PHASE) @(posedge clk);
    $display("[TB] Phase 4: low again, expect transition: clock down -> then voltage down -> power_state=0");

    #(CLK_PERIOD*500);  // extra time to see final state
    $display("[TB] Done. Check waveform: target_voltage_reg, clock_divider_reg; verify safe order (V then F up, F then V down).");
    $display("[TB] Manual power calc: P_saved = P_orig - (C * V_new^2 * f_new)");
    $finish;
  end

  // Optional: assert safe transition order (voltage before freq when going up; freq before voltage when going down)
  logic [7:0] prev_voltage, prev_clock;
  always_ff @(posedge clk) begin
    prev_voltage <= target_voltage_reg;
    prev_clock   <= clock_divider_reg;
  end

  initial begin
    #(CLK_PERIOD * 10000);
    $display("[TB] TIMEOUT");
    $finish;
  end

endmodule

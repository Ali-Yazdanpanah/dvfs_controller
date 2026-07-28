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
    check_state(2'd0, 8'h40, 8'd4, "Phase 1 (Power-Save)");

    // Phase 2: Ramp to high workload (>80%) -> Performance (voltage up first, then clock up)
    workload = 8'd230;  // ~90% after scale
    repeat (CYCLES_PHASE) @(posedge clk);
    $display("[TB] Phase 2: high workload, expect transition: voltage up -> then clock up -> power_state=2");
    check_state(2'd2, 8'h80, 8'd1, "Phase 2 (Performance)");

    // Phase 3: Mid workload (30-80%) -> Balanced
    workload = 8'd128;  // ~50%
    repeat (CYCLES_PHASE) @(posedge clk);
    $display("[TB] Phase 3: mid workload, expect power_state=1 (Balanced), clock_div=2, voltage=0x60");
    check_state(2'd1, 8'h60, 8'd2, "Phase 3 (Balanced)");

    // Phase 4: Drop to low -> (clock down first, then voltage down)
    workload = 8'd25;
    repeat (CYCLES_PHASE) @(posedge clk);
    $display("[TB] Phase 4: low again, expect transition: clock down -> then voltage down -> power_state=0");
    check_state(2'd0, 8'h40, 8'd4, "Phase 4 (Power-Save)");

    #(CLK_PERIOD*500);  // extra time to see final state
    $display("[TB] Done. Check waveform: target_voltage_reg, clock_divider_reg; verify safe order (V then F up, F then V down).");
    $display("[TB] Energy, performance cost and EDP: run `make energy` (traces the");
    $display("[TB] controller with tb/dvfs_trace_tb.sv and integrates it in energy_model.py).");
    if (errors == 0)
      $display("[TB] ==== ALL CHECKS PASSED ====");
    else
      $display("[TB] ==== %0d CHECK(S) FAILED ====", errors);
    $finish;
  end

  //---------------------------------------------------------------------------
  // Self-checking scoreboard
  //---------------------------------------------------------------------------
  // (1) Safe-ordering invariant: on every completed power-state change, the
  //     voltage command must have changed before the clock when going UP, and
  //     the clock must have changed before the voltage when going DOWN.
  // (2) Per-phase state check: each phase must settle to the expected profile.
  // Key the ordering check off the actual command pulses: i2c_start marks a
  // voltage command (I2C/PMBus), mmcm_drp_en marks a clock command (MMCM DRP).
  // (The *_reg outputs are combinational and transiently revert to the
  // current-state default mid-transition, so they are not a reliable marker.)
  integer errors = 0;
  time    t_volt = 0, t_clk = 0;     // time of last voltage / clock command pulse
  logic [1:0] prev_ps;
  logic       sb_armed = 1'b0;       // armed only after reset, once power_state is known

  initial $timeformat(-9, 0, " ns", 0);   // show %t timestamps in ns

  always @(posedge clk) begin
    if (i2c_start)   t_volt = $time;
    if (mmcm_drp_en) t_clk  = $time;

    if (rst) begin
      sb_armed <= 1'b0;              // ignore the x->Balanced settling during reset
    end else if (!sb_armed) begin
      if (!$isunknown(power_state)) begin
        prev_ps  <= power_state;     // baseline = first known state after reset (Balanced)
        sb_armed <= 1'b1;
      end
    end else if (power_state !== prev_ps) begin
      if (power_state > prev_ps) begin
        if (t_volt < t_clk)
          $display("[CHK %0t] UP %0d->%0d  voltage cmd@%0t before clock cmd@%0t  PASS",
                   $time, prev_ps, power_state, t_volt, t_clk);
        else begin
          $display("[CHK %0t] UP %0d->%0d  ORDER VIOLATION clock@%0t not after voltage@%0t  FAIL",
                   $time, prev_ps, power_state, t_clk, t_volt);
          errors = errors + 1;
        end
      end else begin
        if (t_clk < t_volt)
          $display("[CHK %0t] DOWN %0d->%0d  clock cmd@%0t before voltage cmd@%0t  PASS",
                   $time, prev_ps, power_state, t_clk, t_volt);
        else begin
          $display("[CHK %0t] DOWN %0d->%0d  ORDER VIOLATION voltage@%0t not after clock@%0t  FAIL",
                   $time, prev_ps, power_state, t_volt, t_clk);
          errors = errors + 1;
        end
      end
      prev_ps <= power_state;
      $fflush;
    end
  end

  task automatic check_state(input [1:0] exp_ps, input [7:0] exp_v,
                             input [7:0] exp_c, input string label);
    if (power_state === exp_ps && target_voltage_reg === exp_v && clock_divider_reg === exp_c)
      $display("[CHK] %s  ps=%0d volt=0x%02h div=%0d  PASS",
               label, power_state, target_voltage_reg, clock_divider_reg);
    else begin
      $display("[CHK] %s  EXPECTED ps=%0d volt=0x%02h div=%0d  GOT ps=%0d volt=0x%02h div=%0d  FAIL",
               label, exp_ps, exp_v, exp_c, power_state, target_voltage_reg, clock_divider_reg);
      errors = errors + 1;
    end
    $fflush;
  endtask

  initial begin
    #(CLK_PERIOD * 10000);
    $display("[TB] TIMEOUT");
    $finish;
  end

endmodule

//=============================================================================
// dvfs_trace_tb.sv - Workload-shape driver and CSV trace dump for the DVFS
//                    energy study.
//=============================================================================
// This testbench does not check the controller; that is the job of dvfs_tb.sv,
// which remains the functional sign-off testbench. This one drives a chosen
// workload *shape* through the unmodified controller and records what the
// controller did, so that energy_model.py can integrate power over the run.
//
// Nothing here estimates power. It records only what the RTL actually did:
// the workload, the averaged level, the power state, the regulator code, the
// clock divider, the I2C / MMCM command pulses, and whether the FSM was
// mid-transition. All energy numbers are derived from this trace afterwards.
//
// Runtime controls (plusargs, no recompile needed):
//   +SHAPE=steady|bursty|ramp|adversarial   workload shape (default steady)
//   +CSV=<path>                             trace output path
//   +VCD=<path>                             optional VCD dump (off by default)
//
// Compile-time controls (these are DUT parameters, so they need -P):
//   -Pdvfs_trace_tb.COOLDOWN=<n>            COOLDOWN_CYCLES
//   -Pdvfs_trace_tb.EXIT_PERF=<n>           leave-Performance threshold
//   -Pdvfs_trace_tb.EXIT_SAVE=<n>           leave-Power-Save threshold
//   -Pdvfs_trace_tb.HYSTERESIS_FIX=<0|1>    target-state decode variant
//   -Pdvfs_trace_tb.RUN_CYCLES=<n>          run length in base clock cycles
//=============================================================================

`timescale 1ns / 1ps

module dvfs_trace_tb;

  //---------------------------------------------------------------------------
  // Parameters (override with -Pdvfs_trace_tb.NAME=value)
  //---------------------------------------------------------------------------
  parameter int CLK_PERIOD     = 10;      // ns -> 100 MHz base clock
  parameter int WINDOW_N       = 32;
  parameter int COOLDOWN       = 256;
  parameter int THRESH_HIGH    = 80;
  parameter int THRESH_LOW     = 30;
  parameter int EXIT_PERF      = 70;
  parameter int EXIT_SAVE      = 35;
  parameter bit HYSTERESIS_FIX = 1'b1;
  parameter int RUN_CYCLES     = 24000;   // 240 us at 100 MHz
  parameter int SAMPLE_EVERY   = 8;       // periodic trace sample interval

  // Workload shape geometry. Kept as parameters so the shapes are documented
  // numbers rather than magic constants buried in the generator.
  parameter int STEADY_LEVEL   = 153;     // 60% of full-scale 255
  parameter int BURST_PERIOD   = 1600;    // cycles
  parameter int BURST_HIGH_LEN = 480;     // 30% duty
  parameter int BURST_HIGH     = 245;
  parameter int BURST_LOW      = 12;
  parameter int RAMP_MIN       = 5;
  parameter int RAMP_MAX       = 250;
  parameter int ADV_PERIOD     = 400;     // cycles per half-swing pair
  parameter int ADV_LOW        = 196;     // ~77% level: just below THRESH_HIGH
  parameter int ADV_HIGH       = 214;     // ~84% level: just above THRESH_HIGH
  parameter int ADV_NOISE      = 25;      // +/- full-scale noise on adversarial

  //---------------------------------------------------------------------------
  // DUT
  //---------------------------------------------------------------------------
  logic        clk;
  logic        rst;
  logic [7:0]  workload;
  logic [7:0]  workload_level;
  logic [7:0]  target_voltage_reg;
  logic [7:0]  clock_divider_reg;
  logic        mmcm_drp_en;
  logic [6:0]  mmcm_drp_addr;
  logic [15:0] mmcm_drp_data;
  logic        i2c_start;
  logic        i2c_done;
  logic [1:0]  power_state;

  dvfs_top #(
    .WINDOW_N        (WINDOW_N),
    .COOLDOWN_CYCLES (COOLDOWN),
    .THRESH_HIGH     (THRESH_HIGH),
    .THRESH_LOW      (THRESH_LOW),
    .VOLTAGE_NOM     (8'h80),
    .VOLTAGE_MID     (8'h60),
    .VOLTAGE_MIN     (8'h40),
    .CLOCK_DIV_PERF  (1),
    .CLOCK_DIV_BAL   (2),
    .CLOCK_DIV_SAVE  (4),
    .ENTER_PERF      (THRESH_HIGH),
    .EXIT_PERF       (EXIT_PERF),
    .ENTER_SAVE      (THRESH_LOW),
    .EXIT_SAVE       (EXIT_SAVE),
    .HYSTERESIS_FIX  (HYSTERESIS_FIX)
  ) u_dut (
    .clk                (clk),
    .rst                (rst),
    .workload           (workload),
    .workload_level     (workload_level),
    .target_voltage_reg (target_voltage_reg),
    .clock_divider_reg  (clock_divider_reg),
    .mmcm_drp_en        (mmcm_drp_en),
    .mmcm_drp_addr      (mmcm_drp_addr),
    .mmcm_drp_data      (mmcm_drp_data),
    .i2c_start          (i2c_start),
    .i2c_done           (i2c_done),
    .power_state        (power_state)
  );

  initial clk = 1'b0;
  always #(CLK_PERIOD/2) clk = ~clk;

  //---------------------------------------------------------------------------
  // Workload shape generator
  //---------------------------------------------------------------------------
  // Deterministic and simulator-independent: a small LCG rather than $random,
  // so the same shape is produced by Icarus and xsim and the trace is
  // reproducible run to run.
  int unsigned cyc;
  int unsigned lcg;
  string       shape_arg;
  int          shape;     // 0 steady, 1 bursty, 2 ramp, 3 adversarial

  function automatic int unsigned lcg_next();
    lcg = (lcg * 32'd1103515245) + 32'd12345;
    return lcg;
  endfunction

  // Signed noise in [-mag, +mag] drawn from the LCG's high bits.
  function automatic int noise(input int mag);
    int unsigned r;
    r = lcg_next() >> 16;
    return (r % (2*mag + 1)) - mag;
  endfunction

  function automatic int unsigned clamp8(input int v);
    if (v < 0)   return 0;
    if (v > 255) return 255;
    return v;
  endfunction

  // Shape value at a given cycle, before clamping.
  function automatic int shape_value(input int unsigned c);
    int unsigned ph;
    int          half;
    case (shape)
      1: begin  // bursty: high burst then idle
        ph = c % BURST_PERIOD;
        return ((ph < BURST_HIGH_LEN) ? BURST_HIGH : BURST_LOW) + noise(6);
      end
      2: begin  // ramp: triangle from RAMP_MIN up to RAMP_MAX and back
        half = RUN_CYCLES / 2;
        if (c < half)
          return RAMP_MIN + ((RAMP_MAX - RAMP_MIN) * int'(c)) / half + noise(4);
        else
          return RAMP_MAX - ((RAMP_MAX - RAMP_MIN) * (int'(c) - half)) / half + noise(4);
      end
      3: begin  // adversarial: noisy square wave straddling THRESH_HIGH
        ph = c % (2*ADV_PERIOD);
        return ((ph < ADV_PERIOD) ? ADV_HIGH : ADV_LOW) + noise(ADV_NOISE);
      end
      default:  // steady, lightly noisy
        return STEADY_LEVEL + noise(6);
    endcase
  endfunction

  //---------------------------------------------------------------------------
  // CSV trace
  //---------------------------------------------------------------------------
  integer csv;
  string  csv_path;
  string  vcd_path;

  // A row is emitted every SAMPLE_EVERY cycles and additionally on any change
  // of the quantities that determine power, so the piecewise-constant
  // integration performed by energy_model.py is exact rather than sampled.
  logic [1:0] ps_q;
  logic [7:0] volt_q, div_q;
  logic       trans_q;
  logic       in_transition;

  // The FSM is mid-transition whenever it is not in S_STABLE. Read
  // hierarchically so the controller needs no extra debug port.
  assign in_transition = (u_dut.state !== 4'd0);

  int trans_count;   // completed power-state changes
  int i2c_count;     // voltage command pulses
  int mmcm_count;    // clock command pulses

  task automatic emit_row(input string ev);
    $fwrite(csv, "%0t,%0d,%0d,%0d,0x%02h,%0d,%0d,%0d,%0d,%s\n",
            $time, workload, workload_level, power_state,
            target_voltage_reg, clock_divider_reg,
            i2c_start, mmcm_drp_en, in_transition, ev);
  endtask

  initial begin
    if (!$value$plusargs("SHAPE=%s", shape_arg)) shape_arg = "steady";
    // if/else rather than a case on the string: `case` over a string operand
    // aborts at run time in Icarus Verilog 11, whereas string equality is fine.
    if      (shape_arg == "steady")      shape = 0;
    else if (shape_arg == "bursty")      shape = 1;
    else if (shape_arg == "ramp")        shape = 2;
    else if (shape_arg == "adversarial") shape = 3;
    else begin
      $display("[TRACE] ERROR: unknown +SHAPE=%s", shape_arg);
      $fatal(1);
    end

    if (!$value$plusargs("CSV=%s", csv_path)) csv_path = "results/trace.csv";
    csv = $fopen(csv_path, "w");
    if (csv == 0) begin
      $display("[TRACE] ERROR: cannot open %s for writing", csv_path);
      $fatal(1);
    end

    if ($value$plusargs("VCD=%s", vcd_path)) begin
      $dumpfile(vcd_path);
      $dumpvars(0, dvfs_trace_tb);
    end

    // Self-describing header: the energy model reads these back so that a
    // trace can never be paired with the wrong parameters.
    $fwrite(csv, "# shape=%s\n", shape_arg);
    $fwrite(csv, "# clk_period_ns=%0d\n", CLK_PERIOD);
    $fwrite(csv, "# run_cycles=%0d\n", RUN_CYCLES);
    $fwrite(csv, "# window_n=%0d\n", WINDOW_N);
    $fwrite(csv, "# cooldown_cycles=%0d\n", COOLDOWN);
    $fwrite(csv, "# thresh_high=%0d\n", THRESH_HIGH);
    $fwrite(csv, "# thresh_low=%0d\n", THRESH_LOW);
    $fwrite(csv, "# exit_perf=%0d\n", EXIT_PERF);
    $fwrite(csv, "# exit_save=%0d\n", EXIT_SAVE);
    $fwrite(csv, "# hysteresis_fix=%0d\n", HYSTERESIS_FIX);
    $fwrite(csv, "# sample_every=%0d\n", SAMPLE_EVERY);
    $fwrite(csv, "time_ns,workload,workload_level,power_state,voltage_code,");
    $fwrite(csv, "clock_div,i2c_cmd,mmcm_cmd,in_transition,event\n");

    $timeformat(-9, 0, "", 0);
  end

  //---------------------------------------------------------------------------
  // Stimulus and sampling
  //---------------------------------------------------------------------------
  initial begin
    lcg      = 32'h1234_5678;
    cyc      = 0;
    rst      = 1'b1;
    workload = 8'd0;
    trans_count = 0;
    i2c_count   = 0;
    mmcm_count  = 0;

    repeat (20) @(posedge clk);
    rst = 1'b0;

    // Prime the moving-average window before tracing starts, so the first
    // sample is not an artefact of the empty window.
    for (int p = 0; p < WINDOW_N + 4; p++) begin
      workload = clamp8(shape_value(0));
      @(posedge clk);
    end

    ps_q    = power_state;
    volt_q  = target_voltage_reg;
    div_q   = clock_divider_reg;
    trans_q = in_transition;
    emit_row("start");

    for (cyc = 0; cyc < RUN_CYCLES; cyc++) begin
      workload = clamp8(shape_value(cyc));
      @(posedge clk);
      #0;   // settle combinational DUT outputs before sampling

      if (i2c_start)   i2c_count  = i2c_count + 1;
      if (mmcm_drp_en) mmcm_count = mmcm_count + 1;

      if (power_state !== ps_q) begin
        trans_count = trans_count + 1;
        emit_row("state");
        ps_q = power_state;
      end else if (target_voltage_reg !== volt_q || clock_divider_reg !== div_q
                   || in_transition !== trans_q) begin
        emit_row("change");
      end else if (i2c_start || mmcm_drp_en) begin
        emit_row("cmd");
      end else if ((cyc % SAMPLE_EVERY) == 0) begin
        emit_row("sample");
      end

      volt_q  = target_voltage_reg;
      div_q   = clock_divider_reg;
      trans_q = in_transition;
    end

    emit_row("end");
    $fwrite(csv, "# transitions=%0d\n", trans_count);
    $fwrite(csv, "# i2c_commands=%0d\n", i2c_count);
    $fwrite(csv, "# mmcm_commands=%0d\n", mmcm_count);
    $fclose(csv);

    $display("[TRACE] shape=%s cooldown=%0d exit_perf=%0d exit_save=%0d fix=%0d -> %s",
             shape_arg, COOLDOWN, EXIT_PERF, EXIT_SAVE, HYSTERESIS_FIX, csv_path);
    $display("[TRACE] transitions=%0d i2c_cmds=%0d mmcm_cmds=%0d over %0d cycles",
             trans_count, i2c_count, mmcm_count, RUN_CYCLES);
    $finish;
  end

  // Watchdog: RUN_CYCLES plus generous slack for reset and window priming.
  initial begin
    #(CLK_PERIOD * (RUN_CYCLES + 4000) * 2);
    $display("[TRACE] TIMEOUT");
    $fatal(1);
  end

endmodule

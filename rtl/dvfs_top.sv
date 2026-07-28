//=============================================================================
// dvfs_top.sv - DVFS Controller and FSM for Xilinx FPGA SoC
//=============================================================================
// Workload monitor -> FSM with three power profiles. Safe transition:
// Increase Voltage before Frequency; decrease Frequency before Voltage.
// Cooldown timer to prevent chattering. MMCM DRP and I2C/PMBus interfaces.
//=============================================================================

module dvfs_top #(
  parameter int WINDOW_N        = 32,
  parameter int COOLDOWN_CYCLES = 256,
  parameter int THRESH_HIGH     = 80,   // >80% -> Performance
  parameter int THRESH_LOW      = 30,   // <30% -> Power-Save; 30-80% -> Balanced
  parameter int VOLTAGE_NOM     = 8'h80,
  parameter int VOLTAGE_MID     = 8'h60,
  parameter int VOLTAGE_MIN     = 8'h40,
  parameter int CLOCK_DIV_PERF  = 1,
  parameter int CLOCK_DIV_BAL   = 2,
  parameter int CLOCK_DIV_SAVE = 4,
  // Hysteresis thresholds. ENTER_* are the levels at which a profile is
  // entered from Balanced; EXIT_* are the levels at which it is left. The gap
  // (ENTER_PERF-EXIT_PERF, EXIT_SAVE-ENTER_SAVE) is the hysteresis width.
  // Exposed as parameters so the energy study can sweep the width.
  parameter int ENTER_PERF      = THRESH_HIGH,   // >= this -> Performance
  parameter int EXIT_PERF       = 70,            // <  this -> leave Performance
  parameter int ENTER_SAVE      = THRESH_LOW,    // <= this -> Power-Save
  parameter int EXIT_SAVE       = 35,            // >  this -> leave Power-Save
  // Target-state decode variant:
  //   1 = hysteresis active (EXIT_PERF/EXIT_SAVE are honoured).
  //   0 = legacy decode, kept only so the energy study can reproduce and
  //       quantify the original behaviour, in which the Balanced range test
  //       preceded the exit tests and made them unreachable (see below).
  parameter bit HYSTERESIS_FIX  = 1'b1
) (
  input  logic       clk,
  input  logic       rst,
  input  logic [7:0] workload,   // e.g. FIFO occupancy or busy count 0..255
  output logic [7:0] workload_level,  // 0..100 moving average
  output logic [7:0] target_voltage_reg,
  output logic [7:0] clock_divider_reg,
  output logic       mmcm_drp_en,
  output logic [6:0] mmcm_drp_addr,
  output logic [15:0] mmcm_drp_data,
  output logic       i2c_start,
  output logic       i2c_done,
  output logic [1:0] power_state  // 0=PowerSave, 1=Balanced, 2=Performance
);

  //---------------------------------------------------------------------------
  // Workload monitor: moving average over N cycles
  //---------------------------------------------------------------------------
  workload_monitor #(
    .WINDOW_N(WINDOW_N),
    .WORKLOAD_W(8),
    .LEVEL_W(8)
  ) u_workload (
    .clk            (clk),
    .rst            (rst),
    .workload       (workload),
    .workload_level (workload_level)
  );

  //---------------------------------------------------------------------------
  // FSM: Power profiles and safe transition sequence
  //---------------------------------------------------------------------------
  typedef enum logic [3:0] {
    S_STABLE,         // In a power state, cooldown or idle
    S_VOLTAGE_UP,     // Safe: increase voltage first (I2C)
    S_WAIT_I2C_UP,
    S_CLOCK_UP,       // Then increase clock (DRP)
    S_CLOCK_DOWN,     // Safe: decrease clock first (DRP)
    S_VOLTAGE_DOWN,   // Then decrease voltage (I2C)
    S_WAIT_I2C_DOWN
  } state_t;

  state_t state, next_state;
  logic [1:0] target_state;   // 0=PowerSave, 1=Balanced, 2=Performance
  logic [1:0] current_state;
  logic [15:0] cooldown_cnt;
  logic cooldown_done;
  logic i2c_busy, i2c_done_in;

  assign cooldown_done = (cooldown_cnt == 0);

  //---------------------------------------------------------------------------
  // Decide target power state from workload_level.
  //
  // The decision is state-dependent: the level at which a profile is entered
  // differs from the level at which it is left, so a workload hovering near a
  // threshold does not cause the FSM to toggle every time it crosses.
  //
  // The LEGACY decode below is retained under HYSTERESIS_FIX=0 because the
  // original ordering was:
  //     if      (level >= ENTER_PERF)                    -> Performance
  //     else if (level >= THRESH_LOW && <= THRESH_HIGH)   -> Balanced
  //     else if (level <= ENTER_SAVE)                     -> Power-Save
  //     else if (current==Perf && level < EXIT_PERF)      -> Balanced
  //     else if (current==Save && level > EXIT_SAVE)      -> Balanced
  // With ENTER_PERF==THRESH_HIGH and ENTER_SAVE==THRESH_LOW the first three
  // tests already cover every level in 0..100, so the two exit tests are
  // unreachable and EXIT_PERF/EXIT_SAVE have no effect: the controller in fact
  // switched on the single thresholds 80/30 with no hysteresis at all. The
  // energy study measures both decodes so the cost of the defect is quantified
  // rather than asserted.
  //---------------------------------------------------------------------------
  always_comb begin
    target_state = current_state;
    if (HYSTERESIS_FIX) begin
      case (current_state)
        2'd2:    // In Performance: hold until the level falls below EXIT_PERF
          if (workload_level >= EXIT_PERF)          target_state = 2'd2;
          else if (workload_level <= ENTER_SAVE)    target_state = 2'd0;
          else                                      target_state = 2'd1;
        2'd0:    // In Power-Save: hold until the level rises above EXIT_SAVE
          if (workload_level <= EXIT_SAVE)          target_state = 2'd0;
          else if (workload_level >= ENTER_PERF)    target_state = 2'd2;
          else                                      target_state = 2'd1;
        default: // In Balanced: enter a profile on the ENTER_* thresholds
          if (workload_level >= ENTER_PERF)         target_state = 2'd2;
          else if (workload_level <= ENTER_SAVE)    target_state = 2'd0;
          else                                      target_state = 2'd1;
      endcase
    end else begin
      if (workload_level >= ENTER_PERF)
        target_state = 2'd2;   // Performance
      else if (workload_level >= THRESH_LOW && workload_level <= THRESH_HIGH)
        target_state = 2'd1;   // Balanced
      else if (workload_level <= ENTER_SAVE)
        target_state = 2'd0;   // Power-Save
      else if (current_state == 2'd2 && workload_level < EXIT_PERF)
        target_state = 2'd1;
      else if (current_state == 2'd0 && workload_level > EXIT_SAVE)
        target_state = 2'd1;
    end
  end

  // Next state and outputs
  always_comb begin
    next_state = state;
    target_voltage_reg = (current_state == 2'd2) ? VOLTAGE_NOM :
                         (current_state == 2'd1) ? VOLTAGE_MID : VOLTAGE_MIN;
    clock_divider_reg = (current_state == 2'd2) ? CLOCK_DIV_PERF :
                        (current_state == 2'd1) ? CLOCK_DIV_BAL : CLOCK_DIV_SAVE;
    mmcm_drp_en = 1'b0;
    mmcm_drp_addr = 7'd0;
    mmcm_drp_data = 16'd0;
    i2c_start = 1'b0;

    case (state)
      S_STABLE: begin
        if (!cooldown_done)
          next_state = S_STABLE;
        else if (target_state > current_state) begin
          // Going up: voltage first, then clock
          next_state = S_VOLTAGE_UP;
        end else if (target_state < current_state) begin
          // Going down: clock first, then voltage
          next_state = S_CLOCK_DOWN;
        end
      end
      S_VOLTAGE_UP: begin
        target_voltage_reg = (target_state == 2'd2) ? VOLTAGE_NOM : VOLTAGE_MID;
        i2c_start = 1'b1;
        next_state = S_WAIT_I2C_UP;
      end
      S_WAIT_I2C_UP: begin
        target_voltage_reg = (target_state == 2'd2) ? VOLTAGE_NOM : VOLTAGE_MID;
        if (i2c_done_in)
          next_state = S_CLOCK_UP;
        else
          next_state = S_WAIT_I2C_UP;
      end
      S_CLOCK_UP: begin
        clock_divider_reg = (target_state == 2'd2) ? CLOCK_DIV_PERF : CLOCK_DIV_BAL;
        mmcm_drp_en = 1'b1;
        mmcm_drp_addr = 7'h16;   // Example DRP addr for CLKOUT0_DIVIDE
        mmcm_drp_data = (target_state == 2'd2) ? CLOCK_DIV_PERF : CLOCK_DIV_BAL;
        next_state = S_STABLE;
      end
      S_CLOCK_DOWN: begin
        clock_divider_reg = (target_state == 2'd0) ? CLOCK_DIV_SAVE : CLOCK_DIV_BAL;
        mmcm_drp_en = 1'b1;
        mmcm_drp_addr = 7'h16;
        mmcm_drp_data = (target_state == 2'd0) ? CLOCK_DIV_SAVE : CLOCK_DIV_BAL;
        // Every down-transition also lowers voltage after the clock step:
        // Performance->Balanced (0x80->0x60), Performance->Power-Save and
        // Balanced->Power-Save (->0x40). Always proceed to voltage-down so the
        // transition completes and current_state advances (see S_WAIT_I2C_DOWN).
        next_state = S_VOLTAGE_DOWN;
      end
      S_VOLTAGE_DOWN: begin
        target_voltage_reg = (target_state == 2'd0) ? VOLTAGE_MIN : VOLTAGE_MID;
        i2c_start = 1'b1;
        next_state = S_WAIT_I2C_DOWN;
      end
      S_WAIT_I2C_DOWN: begin
        target_voltage_reg = (target_state == 2'd0) ? VOLTAGE_MIN : VOLTAGE_MID;
        if (i2c_done_in)
          next_state = S_STABLE;
        else
          next_state = S_WAIT_I2C_DOWN;
      end
      default: next_state = S_STABLE;
    endcase
  end

  // Sequential: state, current_state, cooldown
  always_ff @(posedge clk) begin
    if (rst) begin
      state <= S_STABLE;
      current_state <= 2'd1;   // Start Balanced
      cooldown_cnt <= COOLDOWN_CYCLES;
    end else begin
      state <= next_state;

      // Update current_state only when full transition is complete
      if (state == S_CLOCK_UP)
        current_state <= target_state;   // Up transition complete (voltage then clock)
      else if (state == S_WAIT_I2C_DOWN && i2c_done_in)
        current_state <= target_state;   // Down transition complete (clock then voltage)

      if (state != S_STABLE && next_state == S_STABLE)
        cooldown_cnt <= COOLDOWN_CYCLES;
      else if (cooldown_cnt != 0)
        cooldown_cnt <= cooldown_cnt - 1;
    end
  end

  assign power_state = current_state;

  //---------------------------------------------------------------------------
  // I2C/PMBus master for voltage commands
  //---------------------------------------------------------------------------
  // Voltage value sent to the regulator over I2C. During the voltage-change
  // states (S_VOLTAGE_UP/S_WAIT_I2C_UP/S_VOLTAGE_DOWN/S_WAIT_I2C_DOWN) the FSM
  // already drives target_voltage_reg to the new setpoint (see the next_state
  // always_comb above), so the command value is simply target_voltage_reg.
  // NOTE: written as a continuous assign on purpose. An equivalent always_comb
  // here created a combinational-scheduling loop that froze simulation time
  // (the clock stopped advancing right after reset deasserted) in iverilog.
  logic [7:0] i2c_voltage_cmd;
  assign i2c_voltage_cmd = target_voltage_reg;

  i2c_master_pmbus #(.TRANSACTION_CYCLES(64)) u_i2c (
    .clk          (clk),
    .rst          (rst),
    .start        (i2c_start),
    .slave_addr   (7'h5C),   // Example regulator I2C address
    .command      (8'h21),   // PMBus VOUT_COMMAND
    .data         (i2c_voltage_cmd),
    .busy         (i2c_busy),
    .done         (i2c_done_in),
    .last_command (),
    .last_data    (),
    .scl_o        (),
    .sda_o        (),
    .sda_i        (1'b1)
  );

  assign i2c_done = i2c_done_in;

endmodule

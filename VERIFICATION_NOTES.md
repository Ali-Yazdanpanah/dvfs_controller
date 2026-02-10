# DVFS Simulation Verification Notes

## Waveform file (dump)

After running simulation from Vivado (GUI or Tcl), the VCD is written to:

- **`project_1/project_1.sim/sim_1/behav/xsim/dump.vcd`** (relative to the `dvfs_controller` folder)

Open this file in the Vivado waveform viewer or in GTKWave for verification.

---

## Waveform Check (0–1 µs)

Verified against RTL: `dvfs_top.sv`, `workload_monitor.sv`, and TB parameters.

### 1. Reset and clock
- **rst**: Asserted for ~150–200 ns then deasserted → DUT exits reset. ✓
- **clk**: Continuous; period matches `CLK_PERIOD` (e.g. 10 ns). ✓

### 2. Workload monitor
- **workload**: 0 until Phase 1, then 20 (decimal). ✓
- **workload_level**: Starts at 0; after workload steps to 20 it ramps 1, 2, 3, 4, 5, 6…  
  This matches the moving average: window of 32, `workload_level = (avg_raw * 100) >> 8` with `avg_raw = sum/32`; as the window fills with 20, the average and level increase. ✓

### 3. Thresholds and power state
- **THRESH_HIGH** = 80, **THRESH_LOW** = 30 (from TB/left panel).
- Max **workload_level** in the shown trace ≈ 6 → below THRESH_LOW (30).
- So **target_state** stays **Balanced (1)**; **current_state** starts at **Balanced (1)** after reset → no transition requested. ✓

### 4. DVFS outputs (correct for “stay in Balanced”)
- **power_state** = 1 (Balanced). ✓
- **target_voltage_reg** = 96 → 0x60 = **VOLTAGE_MID** (Balanced). ✓
- **clock_divider_reg** = 2 = **CLOCK_DIV_BAL**. ✓
- **mmcm_drp_en** = 0, **i2c_start** = 0 → no frequency or voltage change. ✓
- **prev_voltage** = 96, **prev_clock** = 2 → consistent. ✓

### 5. Cooldown
- **COOLDOWN** = 256. After reset, `cooldown_cnt` = 256; transitions are allowed only when `cooldown_done`. In the first ~1 µs (≈100 cycles at 10 ns) the cooldown is still counting down; even if thresholds were crossed, the FSM would stay in S_STABLE until cooldown expires. ✓

---

## Conclusion

For the visible 0–1 µs window, the simulation is **correct**:

- Workload monitor moving average behaves as designed.
- workload_level stays in [0, ~6], so below THRESH_LOW → no request to leave Balanced.
- DUT correctly remains in **Balanced** with voltage 0x60 and clock div 2; no DRP or I2C activity.

To fully verify transitions in the waveform, run long enough to see:

1. **Phase 1**: workload = 20 for many cycles → workload_level crosses below 30 → transition to **Power-Save** (clock down, then voltage down).
2. **Phase 2**: workload = 230 → workload_level > 80 → transition to **Performance** (voltage up, then clock up).
3. **Phase 3**: workload = 128 → **Balanced**.
4. **Phase 4**: workload = 25 → **Power-Save** again.

Then confirm in the wave: **V up before F up**, and **F down before V down**, and that `mmcm_drp_en` / `i2c_start` pulse in that order.

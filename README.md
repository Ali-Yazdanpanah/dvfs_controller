# Dynamic Voltage and Frequency Scaling (DVFS) Controller

SystemVerilog DVFS controller for a Xilinx-based FPGA SoC. Monitors workload, selects one of three power profiles (Performance / Balanced / Power-Save), and drives MMCM DRP and an I2C/PMBus regulator interface for safe voltage/frequency transitions.

## Status

- **DVFS control FSM** — implemented and **verified** by the full-length, self-checking testbench: three profiles, hysteresis, cooldown, and the safe V/F ordering (V-up before F-up; F-down before V-down) are all exercised and checked automatically across every transition. See `VERIFICATION_NOTES.md`.
- **MMCM DRP interface** — modeled (enable/addr/data pulses); not wired to a full MMCM reconfiguration sequence.
- **I2C/PMBus** — a *behavioral interface model* with the correct start/busy/done handshake, **not** a silicon-ready I2C master (no real START/STOP, addressing, ACK/NACK, or clock stretching). Replace `i2c_master_pmbus.sv` with a conformant master before tape-out.

## Modules

| File | Description |
|------|-------------|
| `rtl/workload_monitor.sv` | Moving average of workload (e.g. FIFO occupancy or busy count) over N cycles; outputs 0..100 level. |
| `rtl/i2c_master_pmbus.sv` | **Behavioral model** of the I2C/PMBus regulator interface (start/busy/done handshake) — not a protocol-complete master. See Status below. |
| `rtl/dvfs_top.sv` | Main controller: FSM with three power profiles, safe transition (V before F up, F before V down), cooldown timer, MMCM DRP and I2C interfaces. |

## Power Profiles

| Mode | Workload | Voltage | Clock |
|------|----------|---------|--------|
| **Performance** | >80% | V_nom (0x80) | Max (div=1) |
| **Balanced** | 30–80% | Mid (0x60) | Mid (div=2) |
| **Power-Save** | <30% | V_min (0x40) | Min (div=4) |

Hysteresis: leave Performance when <70%; leave Power-Save when >35%.

## Safe Transition Sequence

- **Going up (e.g. Power-Save → Performance):** increase **voltage first** (I2C/PMBus), then **frequency** (MMCM DRP).
- **Going down:** decrease **frequency first** (MMCM DRP), then **voltage** (I2C/PMBus).

This avoids increasing frequency before voltage (which can cause failures) and avoids leaving voltage high when reducing frequency.

## Low-Power Features

- **Moving average:** Smooths workload so the FSM does not chatter on noise.
- **Cooldown timer:** After each transition, wait COOLDOWN_CYCLES before allowing another change (reduces chattering and power spikes).
- **Hysteresis:** Different enter/exit thresholds to avoid rapid toggling between modes.

## Interfaces

- **Workload:** 8-bit input (e.g. FIFO occupancy 0..255 or busy-cycle count).
- **MMCM DRP:** `mmcm_drp_en`, `mmcm_drp_addr`, `mmcm_drp_data` — drive Xilinx MMCM dynamic reconfiguration for clock scaling.
- **I2C/PMBus:** `i2c_start`, command/data to regulator; `i2c_done` when transaction complete.

## Simulation

The testbench (`tb/dvfs_tb.sv`) is **self-checking**: it drives the workload through all four profiles and automatically verifies the safe ordering (V-up before F-up; F-down before V-down) on every transition plus the settled state of each phase, printing `PASS`/`FAIL` and a final `==== ALL CHECKS PASSED ====` summary.

A `Makefile` wraps the common flows:

```sh
make sim     # compile + run with Icarus Verilog (streams the PASS/FAIL checks)
make test    # same, but exits non-zero on any failed check (CI-friendly)
make wave    # run, then open the VCD in GTKWave
make vivado  # run the same testbench under Vivado xsim via run_sim.tcl
make lint    # elaboration/syntax check only
```

Or directly:

```sh
iverilog -g2012 -s dvfs_tb -o dvfs_sim rtl/*.sv tb/dvfs_tb.sv && vvp dvfs_sim
```

The VCD is written to `dump.vcd` (or `dvfs_sim.vcd` via `run_sim.tcl`).

**Verify in waveform:**

1. **target_voltage_reg** and **clock_divider_reg** change according to workload and profile.
2. **Safe order:** When workload goes up, the voltage command (`i2c_start`) pulses before the clock change (`mmcm_drp_en`). When workload goes down, the clock change pulses before the voltage command.

**Manual power estimate:**

\[ P_{saved} = P_{orig} - (C \cdot V_{new}^2 \cdot f_{new}) \]

Use simulated `target_voltage_reg` and `clock_divider_reg` (or derived \(f_{new}\)) with your board’s C and nominal \(P_{orig}\) to estimate savings.

## Vivado

- **Synthesis / Implementation:** `vivado -mode batch -source build.tcl`
- **Constraints:** `constraints/dvfs.xdc` (create_clock 100 MHz on `clk`).

## Parameters (dvfs_top)

- `WINDOW_N` — moving average window (default 32).
- `COOLDOWN_CYCLES` — cycles to wait after a transition (default 256).
- `THRESH_HIGH` / `THRESH_LOW` — 80% and 30% for Performance and Power-Save.
- `VOLTAGE_NOM` / `VOLTAGE_MID` / `VOLTAGE_MIN` — 8-bit voltage setpoints for regulator.
- `CLOCK_DIV_PERF` / `CLOCK_DIV_BAL` / `CLOCK_DIV_SAVE` — MMCM divide values for each profile.


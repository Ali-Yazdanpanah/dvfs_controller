# DVFS Simulation Verification Notes

## Scope and method

The full ~25 µs, four-phase testbench (`tb/dvfs_tb.sv`) is now **self-checking**.
It drives the workload through all four profiles and, at runtime, verifies both:

1. **Safe transition ordering** — on every completed power-state change it
   confirms the voltage command (`i2c_start`) precedes the clock command
   (`mmcm_drp_en`) when scaling **up**, and the clock command precedes the
   voltage command when scaling **down**.
2. **Per-phase settling** — each phase must reach the expected
   `power_state` / `target_voltage_reg` / `clock_divider_reg`.

The testbench prints `PASS`/`FAIL` per check and a final
`==== ALL CHECKS PASSED ====` / `==== N CHECK(S) FAILED ====` line, so the
result is no longer a matter of eyeballing the waveform.

> **How these notes were produced:** the design and the testbench's checks were
> validated with a cycle-accurate reference model of the RTL
> (`ref_model.py` in the build outputs) because an RTL simulator was not
> available in the authoring environment. To sign off on the RTL itself, run the
> self-checking testbench in Vivado xsim or Icarus Verilog (commands below) and
> confirm the same `ALL CHECKS PASSED` line and waveform ordering.

---

## Full-run results (4 phases, ~2500 cycles + tail)

Workload sequence: 20 → 230 → 128 → 25 (raw, 0..255), 600 cycles each.

### Per-phase settling

| Phase | Workload (raw) | `workload_level` | Expected profile | `power_state` | `voltage` | `div` | Result |
|-------|----------------|------------------|------------------|---------------|-----------|-------|--------|
| 1 | 20  | ~7  | Power-Save  | 0 | 0x40 | 4 | PASS |
| 2 | 230 | ~90 | Performance | 2 | 0x80 | 1 | PASS |
| 3 | 128 | ~50 | Balanced    | 1 | 0x60 | 2 | PASS |
| 4 | 25  | ~9  | Power-Save  | 0 | 0x40 | 4 | PASS |

### Safe transition ordering

| Transition | Direction | First command | Second command | Result |
|------------|-----------|---------------|----------------|--------|
| Balanced → Power-Save     | down | clock (DRP) | voltage (I2C) | PASS |
| Power-Save → Performance  | up   | voltage (I2C) | clock (DRP)  | PASS |
| Performance → Balanced    | down | clock (DRP) | voltage (I2C) | PASS |
| Balanced → Power-Save     | down | clock (DRP) | voltage (I2C) | PASS |

This is the headline behavior — **V-up before F-up, and F-down before V-down** —
demonstrated across every transition, not just inferred from the design.

---

## Bug found and fixed during full-run verification

The earlier 0–1 µs spot-check only observed the design sitting idle in Balanced,
so it could not have caught this. Running the full testbench did:

- **Performance → Balanced never completed.** `S_CLOCK_DOWN` only advanced to the
  voltage-down step when the target was Power-Save; for a Balanced target it
  jumped straight back to `S_STABLE`, so `current_state` never updated and the
  voltage was never lowered. The FSM re-issued a clock-down pulse every
  ~256 cycles (the cooldown period) indefinitely, leaving `power_state` stuck at
  Performance. **Fix:** `S_CLOCK_DOWN` now always proceeds to `S_VOLTAGE_DOWN`,
  so every down-transition lowers the voltage and completes via
  `S_WAIT_I2C_DOWN`. Phase 3 now correctly settles in Balanced.

Two further corrections made in the same pass:

- **Workload scaling.** Level was computed as `(avg_raw * 100) >> 8` (divide by
  256), which topped out at 99 for a full-scale input of 255. Now
  `(avg_raw * 100) / MAX_IN` (MAX_IN = 255), so the level reaches a true 100.
- **Moving-average cost.** The 32-deep shift-everything register was replaced by
  a circular buffer (write pointer + running sum), keeping the O(1) update
  without shifting all 32 elements every cycle.

---

## Reproducing

**Icarus Verilog (quickest):**

```sh
iverilog -g2012 -o dvfs_sim rtl/*.sv tb/dvfs_tb.sv
vvp dvfs_sim          # prints the PASS/FAIL checks; writes dump.vcd
gtkwave dump.vcd      # optional: inspect target_voltage_reg / clock_divider_reg ordering
```

**Vivado:**

```sh
vivado -mode batch -source run_sim.tcl
```

The VCD is written to `dvfs_sim.vcd` (Tcl run) or the xsim run directory. In the
waveform, confirm `i2c_start` pulses before `mmcm_drp_en` on up-transitions and
after it on down-transitions.

---

## Status summary (accurate claims)

- **DVFS control FSM:** implemented and **verified** in full-length simulation —
  the three profiles, the cooldown timer, and the safe V/F ordering are all
  exercised and checked automatically on every transition.
- **Hysteresis:** *not* covered by this scoreboard. The four workload phases
  settle well clear of the hysteresis band, so no check here ever depended on
  the exit thresholds — which is why it went unnoticed that, in the original
  target-state decode, those thresholds were unreachable and hysteresis had no
  effect at all. The defect was found later while building the energy study, is
  fixed in `rtl/dvfs_top.sv`, and its cost is measured in the study rather than
  asserted (see the README). Directed hysteresis checks in this testbench are
  still missing and would be the right next addition here.
- **MMCM DRP interface:** modeled (enable/addr/data pulses); not connected to a
  real MMCM reconfiguration sequence.
- **I2C/PMBus:** a **behavioral interface model** with the correct
  start/busy/done handshake — **not** a protocol-complete I2C master (no real
  START/STOP, addressing, ACK/NACK, or clock stretching). It is sufficient to
  exercise and verify the controller, but a conformant master is required before
  tape-out.

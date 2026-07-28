# Dynamic Voltage and Frequency Scaling (DVFS) Controller

SystemVerilog DVFS controller for a Xilinx-based FPGA SoC. Monitors workload, selects one of three power profiles (Performance / Balanced / Power-Save), and drives MMCM DRP and an I2C/PMBus regulator interface for safe voltage/frequency transitions.

## Status

- **DVFS control FSM** — implemented and **verified** by the full-length, self-checking testbench: three profiles, hysteresis, cooldown, and the safe V/F ordering (V-up before F-up; F-down before V-down) are all exercised and checked automatically across every transition. See `VERIFICATION_NOTES.md`.
- **Energy study** — a **modelled** first-order energy accounting built on traces from real RTL simulation, reporting energy saved, the performance cost, and energy-delay product across workload shapes and controller settings. The headline result is negative and quantified: across the assumed 0.8–1.0 V rail, scaling does not pay for itself — energy-delay product is worse than not scaling at all in every configuration measured. See [Results](#results--modelled-energy-study). Nothing in it is measured silicon.
- **Hysteresis** — the exit thresholds were unreachable in the original target-state decode and had no effect; found while building the study, fixed, and the cost of the defect measured rather than asserted. The original decode is retained behind the `HYSTERESIS_FIX=0` parameter as a deliberate comparison knob, exercised by `make test`. See [What the study found](#what-the-study-found), finding 4.
- **MMCM DRP interface** — modeled (enable/addr/data pulses); not wired to a full MMCM reconfiguration sequence.
- **I2C/PMBus** — a *behavioral interface model* with the correct start/busy/done handshake, **not** a silicon-ready I2C master (no real START/STOP, addressing, ACK/NACK, or clock stretching). Replace `i2c_master_pmbus.sv` with a conformant master before tape-out.

## Modules

| File | Description |
|------|-------------|
| `rtl/workload_monitor.sv` | Moving average of workload (e.g. FIFO occupancy or busy count) over N cycles; outputs 0..100 level. |
| `rtl/i2c_master_pmbus.sv` | **Behavioral model** of the I2C/PMBus regulator interface (start/busy/done handshake) — not a protocol-complete master. See Status below. |
| `rtl/dvfs_top.sv` | Main controller: FSM with three power profiles, safe transition (V before F up, F before V down), cooldown timer, MMCM DRP and I2C interfaces. |
| `tb/dvfs_tb.sv` | Functional sign-off testbench: self-checking scoreboard for the safe-ordering invariant and the settled state of each phase. |
| `tb/dvfs_trace_tb.sv` | Drives four workload shapes through the unmodified controller and dumps a CSV trace for the energy model. Checks nothing; records what happened. |
| `energy_model.py` | Turns a trace into energy, performance-cost and EDP numbers against a no-DVFS baseline. All modelling assumptions are documented at the top of the file. |
| `run_study.py` | Runs the sweeps, aggregates `results/`, draws the figures, and provides the `--gate` regression check. |

## Power Profiles

| Mode | Workload | Voltage | Clock | Throughput provided |
|------|----------|---------|--------|--------|
| **Performance** | >80% | V_nom (0x80) | Max (div=1) | 100% of peak |
| **Balanced** | 30–80% | Mid (0x60) | Mid (div=2) | 50% of peak |
| **Power-Save** | <30% | V_min (0x40) | Min (div=4) | 25% of peak |

Hysteresis: leave Performance when <70%; leave Power-Save when >35%.

Note that the selection bands and the throughput each profile provides do not line up: Balanced is selected for demand up to 80% but provides 50% of peak. The study quantifies what that costs — see [What the study found](#what-the-study-found), finding 5.

## Safe Transition Sequence

- **Going up (e.g. Power-Save → Performance):** increase **voltage first** (I2C/PMBus), then **frequency** (MMCM DRP).
- **Going down:** decrease **frequency first** (MMCM DRP), then **voltage** (I2C/PMBus).

This avoids increasing frequency before voltage (which can cause failures) and avoids leaving voltage high when reducing frequency.

## Low-Power Features

- **Moving average:** Smooths workload so the FSM does not chatter on noise.
- **Cooldown timer:** After each transition, wait COOLDOWN_CYCLES before allowing another change (reduces chattering and power spikes). Swept in the study; see [finding 6](#what-the-study-found).
- **Hysteresis:** Different enter/exit thresholds to avoid rapid toggling between modes. This did not work in the original decode — the exit thresholds were unreachable. Fixed, with the cost of the defect measured; see [finding 4](#what-the-study-found).

## Interfaces

- **Workload:** 8-bit input (e.g. FIFO occupancy 0..255 or busy-cycle count).
- **MMCM DRP:** `mmcm_drp_en`, `mmcm_drp_addr`, `mmcm_drp_data` — drive Xilinx MMCM dynamic reconfiguration for clock scaling.
- **I2C/PMBus:** `i2c_start`, command/data to regulator; `i2c_done` when transaction complete.

## Simulation

The testbench (`tb/dvfs_tb.sv`) is **self-checking**: it drives the workload through all four profiles and automatically verifies the safe ordering (V-up before F-up; F-down before V-down) on every transition plus the settled state of each phase, printing `PASS`/`FAIL` and a final `==== ALL CHECKS PASSED ====` summary.

A `Makefile` wraps the common flows:

```sh
make sim     # compile + run with Icarus Verilog (streams the PASS/FAIL checks)
make test    # CI gate: functional checks, energy model self-test, energy
             #   regression bounds, and README/results consistency. Exits
             #   non-zero if any of the four fails.
make wave    # run, then open the VCD in GTKWave
make vivado  # run the same testbench under Vivado xsim via run_sim.tcl
make lint    # elaboration/syntax check only, both testbenches
```

The energy-study targets are listed under [Reproducing](#reproducing).

Or directly:

```sh
iverilog -g2012 -s dvfs_tb -o dvfs_sim rtl/*.sv tb/dvfs_tb.sv && vvp dvfs_sim
```

The VCD is written to `dump.vcd` (or `dvfs_sim.vcd` via `run_sim.tcl`).

**Verify in waveform:**

1. **target_voltage_reg** and **clock_divider_reg** change according to workload and profile.
2. **Safe order:** When workload goes up, the voltage command (`i2c_start`) pulses before the clock change (`mmcm_drp_en`). When workload goes down, the clock change pulses before the voltage command.

## Results — modelled energy study

**Headline.** Across the assumed 0.8–1.0 V rail, DVFS does not pay for itself on this controller: the energy-delay product is worse than not scaling at all in **every** configuration measured, under both delay models. Energy over a fixed window does fall 53–60%, but charged for the *same amount of work* the saving is 4.5–19.6%, and on sustained load 17% of the demanded work is never done at all. The reason is arithmetic rather than a bug: halving the frequency across a 1.00→0.90 V step buys about 2.5x less power, where EDP needs better than 4x. The regulator would have to reach roughly 0.75 V or below on the Balanced rail before fixed-job EDP turns favourable — which is the one change that would flip the conclusion, and it is a board-level decision, not an RTL one.

All figures below are modelled, not measured. If you take one number from this study, take that one, not the 60%.

**These numbers are modelled, not measured.** The switching activity comes from real RTL simulation of the controller; the power that activity is turned into comes from a first-order model with assumed device parameters, listed under [Assumptions](#assumptions) below. Absolute watts are normalised to a 1.0 W Performance reference, so the results are meaningful as ratios only. There is no post-implementation power analysis and no silicon measurement anywhere in this flow.

The flow is: `tb/dvfs_trace_tb.sv` drives a workload shape through the unmodified controller and records what it did; `energy_model.py` integrates that trace; the no-DVFS baseline is the **same trace** re-evaluated with the power state pinned to Performance. Every number below and in `results/` is produced by that flow. Regenerate everything with `make study`.

Two delay definitions are reported, because they disagree and quoting only one would be misleading:

- **Model A, live workload.** The workload input is read as demand arriving over time; unserved demand queues, and the core drains the queue at its current clock rate. The delay term is the mean latency of a unit of work — its queueing time plus its execution time. This answers "is the system still responsive?"
- **Model B, fixed job.** The same total work is assumed available up front, and the delay is the time taken to deliver it. This is the classic energy-to-complete-a-fixed-job question.

<!-- The four tables below are generated by run_study.py into results/results_tables.md. -->

### Headline: DVFS versus pinned Performance, by workload shape

| Workload | Transitions | Energy saved, fixed time | Energy saved, fixed job (Model B) | Delay cost (Model B) | EDP (Model B) | Mean latency (Model A) | Note |
|---|---:|---:|---:|---:|---:|---:|---|
| steady | 0 | +59.8% | +19.6% | +100.1% | -61.0% | x2004.2 | capacity-limited: 17% of demand unfinished |
| bursty | 30 | +60.2% | +4.5% | +133.9% | -123.3% | x85.2 | - |
| ramp | 5 | +53.3% | +10.7% | +74.4% | -55.7% | x318.2 | - |
| adversarial | 1 | +0.7% | -0.1% | +0.9% | -1.0% | x4.1 | - |

Two energy columns, because they differ by up to a factor of thirteen. **Fixed time** is energy over the identical simulated window, during which the DVFS run may deliver less work than the baseline — this is the figure normally quoted for DVFS. **Fixed job** is the energy to complete the same amount of work. Neither is wrong; neither should be quoted without saying which it is.

Negative EDP means worse than not scaling at all. "Capacity-limited" means the controller never provided enough throughput for the demand it was given, so its queue never drained; the Model A latency for those rows grows with the length of the run and is not a stable figure.

![Energy, delay and EDP by workload shape](results/fig1_workload_shapes.png)

### What the study found

**1. The energy saving is large at fixed time and modest at fixed work: 53–60% versus 4.5–19.6%.** Over the identical simulated window the controller draws 0.40–0.47 W against the 1.0 W pinned-Performance reference, so window energy falls by 53–60% on steady, bursty and ramp. But the DVFS run does not deliver the same work in that window. Charged for the *same job*, the saving is 19.6% on steady, 10.7% on ramp and 4.5% on bursty — and on steady, 17% of the demanded work is never done at all, so part of even the fixed-time figure is unfinished work rather than efficiency. Quote the fixed-time number if you like, but not without the label.

**2. On the adversarial workload the saving is essentially zero, by design: +0.7% at fixed time, −0.1% at fixed work.** That shape oscillates either side of the 80% threshold, and with hysteresis working the controller enters Performance once and holds it — one transition in 24k cycles. There is nothing to save because the demand genuinely never drops. Its purpose in the study is not to show a saving but to stress the hysteresis and cooldown logic, which is where it does the work (findings 4 and 6).

**3. The saving is bought with a large performance cost, and EDP is worse than no-DVFS in every configuration measured.** Under the fixed-job model the completion time roughly doubles, and no combination of shape, cooldown or hysteresis width tested produced a positive EDP. This is the expected result for V²f scaling across a narrow voltage range rather than a disappointment: halving the frequency buys about 2.5x less power, where EDP would need better than 4x. It is also the reason the report leads with three metrics instead of the energy number alone.

**4. The hysteresis exit thresholds were dead code, and the defect flattered the energy number.** In the original target-state decode the Balanced-range test preceded both exit tests, and with `ENTER_PERF == THRESH_HIGH` and `ENTER_SAVE == THRESH_LOW` the first three tests already covered every level in 0..100. `EXIT_PERF` and `EXIT_SAVE` therefore had no effect and the controller switched on the single thresholds 80/30 with no hysteresis at all, contrary to this README. The sweep below demonstrates it directly: under the legacy decode, varying the hysteresis width changes *nothing*, to the last digit.

| Target-state decode | Transitions | Energy saved, fixed time | Energy saved, fixed job | EDP (Model B) | Mean latency (Model A) | Note |
|---|---:|---:|---:|---:|---:|---|
| legacy (exit tests unreachable) | 60 | +30.7% | -4.3% | -76.7% | x2721.8 | capacity-limited: 22% of demand unfinished |
| hysteresis active | 1 | +0.7% | -0.1% | -1.0% | x4.1 | - |

Note which way round this goes. The **buggy** version reports a *better* fixed-time energy saving — 30.7% against 0.7% — because chattering between profiles parks the core in a lower state for half the run. Charged for the work it failed to do, that saving inverts: the defect **costs** 4.3% more energy than not scaling at all, leaves 22% of the demanded work unfinished, spends about 17% of the run stalled mid-transition, and makes 60 transitions instead of 1. Energy alone reports the defect as an improvement. This is the clearest argument in the study for reporting three metrics rather than one, and it is a claim about evaluation method rather than about DVFS: the mechanism is that chattering parks the core in low-power states, so it burns less energy **per second** while completing less work and paying sixty transition costs, so it burns more energy **per unit of work**. The two framings disagree in sign, and `make test` asserts both signs — that the legacy decode still looks better on fixed-time energy, and that it still costs energy per unit of work — because the argument is only as good as the measurement behind it.

The two rows above come from the same RTL, selected by the `HYSTERESIS_FIX` parameter. **It is a deliberate comparison knob, not leftover scaffolding.** `HYSTERESIS_FIX=1` is the default and the corrected decode; `0` reproduces the original unreachable-exit-test behaviour, and exists so that the cost of the defect stays reproducible on demand instead of being a claim in a commit message. `make test` asserts both ends of it — with the fix active the adversarial workload must stay at or below 4 transitions, with the legacy decode it must still produce at least 40, and the sign inversion between the two energy framings must still hold — so neither the fix nor the comparison can rot silently. There is no reason to build a real design with `0`.

![Hysteresis width sweep](results/fig3_hysteresis_width.png)

**5. The profile selection bands are inconsistent with the throughput the profiles provide.** Balanced is selected for demand up to 80% of peak but delivers 50%, so a sustained 60% load is under-served indefinitely: the steady row above is capacity-limited, with 2402 cycles of work still outstanding at the end of the run. A large part of that headline 59.8% "saving" is therefore not efficiency, it is unfinished work. Selecting each profile only where it can keep up removes the backlog entirely and costs almost all of the saving:

| Workload | Thresholds | Energy saved, fixed time | Mean latency (Model A) | Work left unfinished | Note |
|---|---|---:|---:|---:|---|
| steady | as designed (80/30) | +59.8% | x2004.2 | 2402 cycles | capacity-limited: 17% of demand unfinished |
| steady | capacity-consistent (45/20) | +0.7% | x1.7 | 0 cycles | - |
| bursty | as designed (80/30) | +60.2% | x85.2 | 0 cycles | - |
| bursty | capacity-consistent (45/20) | +59.4% | x77.2 | 0 cycles | - |

The real conclusion is not that one threshold set beats the other, but that three V/f operating points are too coarse: a sustained 60% demand can only be served by the 100% profile, so there is nothing for the controller to exploit. Workloads with genuine idle time (bursty) keep almost all of their saving under either threshold set.

**This one is known and deliberately not fixed.** Of the three problems the study surfaced, two were defects and are fixed in this work: the unreachable hysteresis exit tests (RTL) and a false verification claim (documentation). This third one is a *finding*, not a defect — repairing it means changing which demand each profile is selected for, and that is a design decision about the power/responsiveness policy, not a repair. It is out of scope here deliberately, and it is the clearest piece of future work. The fix would be to match the selection bands to the throughput each profile actually delivers, so that Balanced at `div=2` is never selected for demand above roughly 50% and Power-Save at `div=4` never above roughly 25%; the numbers above show that on its own this trades nearly all of the saving on sustained load, so the change worth making alongside it is a finer V/f table rather than only a re-banding. Deciding that needs a target board and a power budget, which this repo does not have.

**6. Cooldown trades chattering against responsiveness, and the useful range is narrow.** On the adversarial workload with the legacy decode, transitions fall from 60 to 8 as `COOLDOWN_CYCLES` goes from 8 to 2048, but latency never recovers; with hysteresis active the transition count is already 1, and a long cooldown only makes the controller slower to react.

![Cooldown sweep](results/fig2_cooldown_sweep.png)

**7. Transition overhead is visible in both metrics.** The safe V/F ordering means voltage rises before frequency does, so the controller briefly pays the higher rail at the lower clock; the inset below shows that step. Because the model takes the stall time and the rail voltage from the trace rather than from a tuned penalty constant, chattering is penalised automatically in energy and in latency.

![Modelled power timeline](results/fig4_power_timeline.png)

### Assumptions

Every assumption is a named constant at the top of `energy_model.py` and is recorded into `results/study.json` next to the numbers it produced.

| Assumption | Value | Note |
|---|---|---|
| Regulator code to volts | `0x80`→1.00 V, `0x60`→0.90 V, `0x40`→0.80 V | A modelling assumption about the board's regulator, not something the RTL knows. Override with `--voltage-map`. |
| Divider to frequency | div 1/2/4 → 100/50/25 MHz | Base clock from `constraints/dvfs.xdc`. |
| Dynamic power | `P_dyn = alpha*C*V²*f` | `alpha*C` is a single constant, **normalised** so the Performance point totals 1.0 W. Not a claim about any real board. |
| Static power | `P_leak = I_leak(V)*V`, `I_leak` exponential in V | Crude stand-in for subthreshold and DIBL behaviour; normalised to a 20% share of power at the Performance point. Frequency- and temperature-independent. |
| Transition cost | taken from the trace | The core delivers no work while the FSM is out of `S_STABLE`, and the power integrated is whatever rail and divider the RTL was actually driving. Regulator slew losses and MMCM relock power are not modelled. |
| Workload interpretation | 8-bit input = demand as a fraction of peak throughput | Needed for the delay metrics. The energy figures do not depend on it; the Model A latency figures depend on it strongly. |

Because assumption 1 does more work than any of the others, the study re-integrates the same traces against more aggressive regulator tables so the reader can see how much rests on it:

| Balanced rail | Power-Save rail | Energy saved, fixed time (steady) | EDP (steady, Model B) | Energy saved, fixed time (bursty) | EDP (bursty, Model B) |
|---:|---:|---:|---:|---:|---:|
| 0.90 V | 0.80 V | +59.8% | -61.0% | +60.2% | -123.3% |
| 0.85 V | 0.75 V | +66.2% | -35.2% | +62.4% | -111.4% |
| 0.80 V | 0.70 V | +71.4% | -14.6% | +64.2% | -101.7% |
| 0.75 V | 0.65 V | +75.6% | **+2.5%** | +65.6% | -93.7% |
| 0.70 V | 0.60 V | +79.3% | +17.0% | +66.9% | -86.8% |
| 0.65 V | 0.55 V | +82.4% | +29.5% | +68.0% | -80.7% |

Fixed-job EDP only turns favourable if the regulator can drop the Balanced rail to about 0.75 V or below. At the assumed 0.90 V it cannot, and that single assumption is what decides the sign of the headline EDP result.

### Limitations

- Everything here is a **modelled** first-order estimate driven by simulated switching activity. It is not measured silicon, and it is not a post-implementation power analysis: there is no synthesis, no placed-and-routed netlist and no SAIF-based activity from Vivado in this flow. Treat the absolute watts as normalised units.
- `alpha*C` is a single constant for the whole design, so the model cannot distinguish clock-tree power from logic power, and it assumes switching activity per cycle is independent of the power state.
- The leakage term is a shape, not a device characterisation. There are no process corners and no temperature dependence, and leakage is the term that most affects whether deep scaling pays off.
- Regulator slew energy, MMCM relock energy and the energy of the I2C traffic itself are not modelled. The transition penalty captured is the stall and the raised-voltage dwell, both measured from the trace.
- The delay metrics rest on reading the 8-bit workload input as a demand rate referenced to peak throughput. If the signal is instead a utilisation measured at the *current* clock, the controller is a closed loop and the queueing results would need reworking. The energy results are unaffected.
- `i2c_master_pmbus.sv` remains a **behavioral interface model**, not a protocol-complete I2C master, and the MMCM DRP interface is still modelled rather than driving a full reconfiguration sequence. The energy model reads the command pulses these interfaces produce, so their timing (64 cycles per I2C transaction) enters the transition overhead; a conformant master would change those timings.
- The workload shapes are synthetic and deliberately include an adversarial case. They are not traces of any real application.
- The profile selection bands remain inconsistent with the throughput each profile provides. This is a known, unfixed finding rather than an oversight — see [finding 5](#what-the-study-found) for why it is deferred and what the fix would be.

### Reproducing

```sh
make study      # 46 simulations, then aggregate and plot into results/
make energy     # one shape end to end, with the full report
make energy SHAPE=adversarial
make selftest   # energy model against hand-worked values
make gate       # the regression bounds used by `make test`
```

`results/` holds the figures, `study.json` (every metric, plus the assumptions and provenance), `summary.csv` (one row per sweep point) and `results_tables.md` (the tables above, generated). Per-run traces are written to `results/traces/` and are not tracked.

## Vivado

- **Synthesis / Implementation:** `vivado -mode batch -source build.tcl`
- **Constraints:** `constraints/dvfs.xdc` (create_clock 100 MHz on `clk`).

## Parameters (dvfs_top)

- `WINDOW_N` — moving average window (default 32).
- `COOLDOWN_CYCLES` — cycles to wait after a transition (default 256).
- `THRESH_HIGH` / `THRESH_LOW` — 80% and 30% for Performance and Power-Save.
- `VOLTAGE_NOM` / `VOLTAGE_MID` / `VOLTAGE_MIN` — 8-bit voltage setpoints for regulator.
- `CLOCK_DIV_PERF` / `CLOCK_DIV_BAL` / `CLOCK_DIV_SAVE` — MMCM divide values for each profile.
- `ENTER_PERF` / `EXIT_PERF` — enter Performance at or above `ENTER_PERF` (default `THRESH_HIGH`), leave below `EXIT_PERF` (default 70). The gap is the hysteresis width.
- `ENTER_SAVE` / `EXIT_SAVE` — enter Power-Save at or below `ENTER_SAVE` (default `THRESH_LOW`), leave above `EXIT_SAVE` (default 35).
- `HYSTERESIS_FIX` — 1 (default) uses the corrected state-dependent decode; 0 reproduces the original decode in which the exit tests were unreachable, and exists only so the study can measure the defect. Leave it at 1 for any real use.


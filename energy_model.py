#!/usr/bin/env python3
"""First-order energy model for the DVFS controller.

This script turns a simulation trace produced by ``tb/dvfs_trace_tb.sv`` into
energy, performance-cost and energy-delay-product numbers, and compares the
controller against a no-DVFS baseline.

    python3 energy_model.py results/traces/bursty.csv
    python3 energy_model.py results/traces/bursty.csv --json out.json
    python3 energy_model.py --selftest

WHAT THIS IS, AND WHAT IT IS NOT
--------------------------------
Every number produced here is *modelled*, not measured. The switching activity
comes from a real RTL simulation of the controller, but the power that activity
is turned into comes from the first-order expressions below, with assumed
device parameters. There is no post-implementation power analysis and no
silicon measurement anywhere in this flow. Absolute watts and joules are
therefore normalised, not claimed: results are only meaningful as ratios.

MODELLING ASSUMPTIONS (all of them, stated openly)
--------------------------------------------------
1. Regulator code to volts. The controller writes an 8-bit PMBus VOUT code.
   The mapping to volts is an assumption about the board's regulator, not
   something the RTL knows:
       0x80 -> 1.00 V, 0x60 -> 0.90 V, 0x40 -> 0.80 V
   These are plausible values for an FPGA core rail with a nominal 1.0 V.

2. Divider to frequency. The base clock is 100 MHz (constraints/dvfs.xdc):
       div 1 -> 100 MHz, div 2 -> 50 MHz, div 4 -> 25 MHz

3. Dynamic power  P_dyn = alpha*C*V^2*f, with the activity-capacitance product
   alpha*C treated as a single constant, independent of state. It is
   *normalised* so that the Performance operating point (1.00 V, 100 MHz)
   dissipates exactly P_REF_W (default 1.0 W) in total. Nothing here claims a
   real board dissipates 1 W; the normalisation makes every result a ratio.

4. Static power  P_leak = I_leak(V) * V, with an exponential dependence on
   supply voltage, I_leak(V) = I0 * exp((V - V_REF) / LEAK_V_SCALE). This is a
   crude stand-in for the combined subthreshold and DIBL behaviour of a real
   part. I0 is normalised so that leakage is LEAK_FRACTION_AT_REF (default
   20%) of the total power at the Performance point. Leakage is taken as
   frequency-independent and temperature-independent.

5. Transition cost is taken from the trace, not invented. While the FSM is not
   in S_STABLE the core is assumed to deliver no useful work (a real V/F change
   stalls the core: the MMCM must relock and the rail must settle), and the
   power integrated is whatever voltage and divider the RTL was actually
   driving at that moment. Because the controller raises voltage *before*
   frequency when scaling up, the cost of that safe ordering appears in the
   energy figure automatically, and chattering is penalised in both energy and
   delay without any hand-tuned penalty term. The regulator's own slew losses
   and the MMCM relock power are NOT modelled.

6. Work and delay. "Work" is measured in work-units, one unit being one cycle
   at the 100 MHz base clock. The 8-bit workload input is read as instantaneous
   demand: a value w means the core is being asked for w/255 of its peak
   throughput. Two delay definitions are reported, because they answer
   different questions and a single one would be misleading:

     Model A, live workload. Demand arrives over time and queues in a backlog;
       the core drains the backlog at its current clock rate. The delay term is
       the mean latency of a unit of demanded work: its queueing time (from
       Little's law) plus its execution time. The makespan is reported too, but
       is not used for EDP, because the trace has a fixed wall duration and the
       makespan is therefore near-identical for both runs whenever the queue
       drains before the trace ends. This is the responsiveness question.

     Model B, fixed job. The same total work is assumed available up front.
       Delay is the time taken to deliver it. This is the classic
       energy-to-complete-a-fixed-job question, and it is the one the
       Performance baseline wins most easily.

7. Baseline. The no-DVFS baseline is the *same trace* re-evaluated with the
   power state pinned to Performance: 1.00 V, 100 MHz, no transitions, no
   stalls. Using the identical workload trace for both is what makes the
   comparison fair.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Model parameters. Every assumption above is one of these constants.
# ---------------------------------------------------------------------------
VOLTAGE_MAP_V = {0x80: 1.00, 0x60: 0.90, 0x40: 0.80}
F_BASE_HZ = 100e6                 # constraints/dvfs.xdc: create_clock 100 MHz
P_REF_W = 1.0                     # total power at the Performance point
LEAK_FRACTION_AT_REF = 0.20       # share of P_REF_W that is static at 1.00 V
V_REF = 1.00                      # Performance rail voltage
LEAK_V_SCALE = 0.12               # volts per e-fold of leakage current
WORKLOAD_FULL_SCALE = 255         # 8-bit workload input full scale

# Normalisation, derived from the constants above (never hand-typed).
_P_DYN_REF = P_REF_W * (1.0 - LEAK_FRACTION_AT_REF)
_P_LEAK_REF = P_REF_W * LEAK_FRACTION_AT_REF
ALPHA_C = _P_DYN_REF / (V_REF**2 * F_BASE_HZ)     # farads (effective)
I_LEAK_REF_A = _P_LEAK_REF / V_REF                # amps at V_REF

PERF_VOLTAGE_CODE = 0x80
PERF_CLOCK_DIV = 1


def set_voltage_map(mapping: dict[int, float]) -> None:
    """Replace the regulator-code-to-volts assumption.

    Provided so a reviewer can re-run the whole study against their own board's
    regulator table instead of taking assumption 1 on trust. The normalisation
    is anchored at V_REF (the Performance rail), so changing the lower rails
    does not silently rescale the reference point.
    """
    if PERF_VOLTAGE_CODE not in mapping:
        raise ValueError("the Performance voltage code must be present")
    if abs(mapping[PERF_VOLTAGE_CODE] - V_REF) > 1e-9:
        raise ValueError(
            f"the Performance rail must stay at V_REF={V_REF} V, otherwise the "
            "alpha*C normalisation no longer corresponds to P_REF_W")
    VOLTAGE_MAP_V.clear()
    VOLTAGE_MAP_V.update(mapping)


def parse_voltage_map(spec: str) -> dict[int, float]:
    """Parse "0x80=1.00,0x60=0.85,0x40=0.70" into a mapping."""
    out = {}
    for item in spec.split(","):
        code, volts = item.split("=")
        out[int(code, 16)] = float(volts)
    return out


def p_dynamic(v: float, f_hz: float) -> float:
    """Dynamic power, alpha*C*V^2*f."""
    return ALPHA_C * v * v * f_hz


def p_static(v: float) -> float:
    """Static power, I_leak(V)*V with I_leak exponential in V."""
    i_leak = I_LEAK_REF_A * math.exp((v - V_REF) / LEAK_V_SCALE)
    return i_leak * v


def p_total(v: float, f_hz: float) -> float:
    return p_dynamic(v, f_hz) + p_static(v)


def freq_hz(clock_div: int) -> float:
    return F_BASE_HZ / clock_div


# ---------------------------------------------------------------------------
# Trace reading
# ---------------------------------------------------------------------------
class Trace:
    """A parsed simulation trace: metadata plus piecewise-constant samples."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.meta: dict[str, str] = {}
        self.rows: list[dict] = []
        self._read()

    def _read(self) -> None:
        header: list[str] | None = None
        with self.path.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                if line.startswith("#"):
                    # "# key=value" metadata, emitted before and after the data.
                    body = line.lstrip("# ").strip()
                    if "=" in body:
                        k, v = body.split("=", 1)
                        self.meta[k.strip()] = v.strip()
                    continue
                if header is None:
                    header = line.split(",")
                    continue
                parts = line.split(",")
                if len(parts) != len(header):
                    raise ValueError(f"{self.path}: malformed row: {line}")
                row = dict(zip(header, parts))
                self.rows.append({
                    "t_s": int(row["time_ns"]) * 1e-9,
                    "workload": int(row["workload"]),
                    "level": int(row["workload_level"]),
                    "state": int(row["power_state"]),
                    "vcode": int(row["voltage_code"], 16),
                    "div": int(row["clock_div"]),
                    "in_transition": int(row["in_transition"]),
                    "event": row["event"],
                })
        if len(self.rows) < 2:
            raise ValueError(f"{self.path}: need at least two trace rows")
        for r in self.rows:
            if r["vcode"] not in VOLTAGE_MAP_V:
                raise ValueError(
                    f"{self.path}: voltage code 0x{r['vcode']:02x} is not in the "
                    "documented mapping; extend VOLTAGE_MAP_V")

    def meta_int(self, key: str, default: int | None = None) -> int:
        if key in self.meta:
            return int(self.meta[key])
        if default is None:
            raise KeyError(f"{self.path}: missing metadata '{key}'")
        return default

    @property
    def shape(self) -> str:
        return self.meta.get("shape", "unknown")

    @property
    def duration_s(self) -> float:
        return self.rows[-1]["t_s"] - self.rows[0]["t_s"]


# ---------------------------------------------------------------------------
# Integration
# ---------------------------------------------------------------------------
def integrate(trace: Trace, pinned: bool = False) -> dict:
    """Integrate power and work over a trace.

    ``pinned=True`` evaluates the same workload with the power state forced to
    Performance and no transitions: the no-DVFS baseline.

    Each row holds the values that were in force from that row's timestamp
    until the next row's timestamp, so the integral is exact for the recorded
    state sequence rather than an average over samples.
    """
    energy_j = 0.0
    work_units = 0.0            # work delivered by the core
    demand_units = 0.0          # work asked for by the workload input
    backlog = 0.0               # Model A queue, in work-units
    backlog_time_integral = 0.0
    peak_backlog = 0.0
    stall_s = 0.0
    transitions = 0
    energy_samples: list[tuple[float, float, float]] = []  # (t, cum_energy, cum_work)

    rows = trace.rows
    t0 = rows[0]["t_s"]
    prev_state = rows[0]["state"]

    for i in range(len(rows) - 1):
        r, nxt = rows[i], rows[i + 1]
        dt = nxt["t_s"] - r["t_s"]
        if dt < 0:
            raise ValueError("trace timestamps are not monotonic")

        if pinned:
            vcode, div, stalled = PERF_VOLTAGE_CODE, PERF_CLOCK_DIV, 0
        else:
            vcode, div, stalled = r["vcode"], r["div"], r["in_transition"]

        v = VOLTAGE_MAP_V[vcode]
        f = freq_hz(div)

        energy_j += p_total(v, f) * dt
        if stalled:
            stall_s += dt
            served_rate = 0.0
        else:
            served_rate = f
        work_units += served_rate * dt

        # Model A: demand arrives and queues; the core drains it at served_rate.
        demand_rate = (r["workload"] / WORKLOAD_FULL_SCALE) * F_BASE_HZ
        demand_units += demand_rate * dt
        # Piecewise-linear backlog over the interval. When the queue is draining
        # it may empty part way through the interval, and only the time until it
        # empties contributes to the time-integral of queue length. An empty
        # queue with net drain contributes nothing (and must never contribute a
        # negative amount).
        net = demand_rate - served_rate
        if net >= 0:
            backlog_time_integral += (backlog + 0.5 * net * dt) * dt
            backlog += net * dt
        else:
            t_empty = min(dt, backlog / (-net)) if backlog > 0.0 else 0.0
            backlog_time_integral += (backlog + 0.5 * net * t_empty) * t_empty
            backlog = max(0.0, backlog + net * dt)

        peak_backlog = max(peak_backlog, backlog)

        if not pinned and nxt["state"] != prev_state:
            transitions += 1
            prev_state = nxt["state"]

        energy_samples.append((r["t_s"] - t0, energy_j, work_units))

    duration_s = rows[-1]["t_s"] - t0

    # --- Model A delay: finish the arrived work, draining any residue at the
    # rate in force at the end of the trace.
    final_div = PERF_CLOCK_DIV if pinned else rows[-1]["div"]
    final_vcode = PERF_VOLTAGE_CODE if pinned else rows[-1]["vcode"]
    drain_rate = freq_hz(final_div)
    drain_s = backlog / drain_rate if backlog > 0 else 0.0
    drain_energy_j = p_total(VOLTAGE_MAP_V[final_vcode], drain_rate) * drain_s
    completion_s = duration_s + drain_s
    energy_a_j = energy_j + drain_energy_j
    mean_backlog = backlog_time_integral / duration_s if duration_s else 0.0
    mean_demand_rate = demand_units / duration_s if duration_s else 0.0
    # Little's law: mean queueing delay = mean queue length / mean arrival rate.
    mean_queue_delay_s = (mean_backlog / mean_demand_rate) if mean_demand_rate else 0.0

    # Mean execution time of one work-unit, i.e. the average of 1/f over the
    # time the core was actually running. A pinned-Performance core sits at
    # 1/100 MHz = 10 ns; a scaled core is a mix of 10/20/40 ns. Adding this to
    # the queueing delay gives the mean latency of a unit of demanded work,
    # which is the delay term Model A uses for EDP. Without the execution term
    # the baseline's delay would be identically zero (it never queues) and the
    # ratio would be meaningless.
    busy_s = duration_s - stall_s
    mean_service_s = (busy_s / work_units) if work_units else 0.0
    mean_latency_s = mean_queue_delay_s + mean_service_s

    return {
        "energy_j": energy_j,
        "energy_model_a_j": energy_a_j,
        "work_units": work_units,
        "demand_units": demand_units,
        "duration_s": duration_s,
        "stall_s": stall_s,
        "transitions": transitions,
        "residual_backlog_units": backlog,
        "peak_backlog_units": peak_backlog,
        "mean_backlog_units": mean_backlog,
        "mean_queue_delay_s": mean_queue_delay_s,
        "mean_service_s": mean_service_s,
        "mean_latency_s": mean_latency_s,
        "drain_s": drain_s,
        "completion_s": completion_s,
        "_samples": energy_samples,
        "_final": (final_vcode, final_div),
    }


def time_to_work(run: dict, quota_units: float) -> tuple[float, float]:
    """Model B: when was ``quota_units`` of work delivered, and at what energy?

    Interpolates within the trace. If the run never delivers the quota, the
    shortfall is extrapolated at the rate in force at the end of the trace, and
    the energy of that extension is added, so the comparison stays fair for
    runs that could not keep up.
    """
    samples = run["_samples"]
    prev_t, prev_e, prev_w = samples[0]
    for t, e, w in samples:
        if w >= quota_units:
            if w == prev_w:
                return t, e
            frac = (quota_units - prev_w) / (w - prev_w)
            return prev_t + frac * (t - prev_t), prev_e + frac * (e - prev_e)
        prev_t, prev_e, prev_w = t, e, w

    # Shortfall: extend at the final operating point.
    vcode, div = run["_final"]
    rate = freq_hz(div)
    shortfall = quota_units - run["work_units"]
    extra_s = shortfall / rate
    extra_j = p_total(VOLTAGE_MAP_V[vcode], rate) * extra_s
    return run["duration_s"] + extra_s, run["energy_j"] + extra_j


def analyse(trace: Trace) -> dict:
    """Full metric set for one trace: DVFS run, pinned baseline, and deltas."""
    dvfs = integrate(trace, pinned=False)
    base = integrate(trace, pinned=True)

    # Model B quota: the total work the workload actually asked for. Identical
    # for both runs by construction, since both read the same trace.
    quota = dvfs["demand_units"]
    t_b_dvfs, e_b_dvfs = time_to_work(dvfs, quota)
    t_b_base, e_b_base = time_to_work(base, quota)

    # If the controller never provides enough capacity for the demand it is
    # given, the Model A queue never drains and the mean latency keeps growing
    # with the length of the observation window. Those latency and EDP figures
    # are then a property of the run length as much as of the controller, so
    # flag them rather than quoting them as if they were stable.
    capacity_limited = dvfs["residual_backlog_units"] > 0.01 * quota

    def pct_saving(new: float, old: float) -> float:
        return 100.0 * (old - new) / old if old else 0.0

    def pct_increase(new: float, old: float) -> float:
        return 100.0 * (new - old) / old if old else 0.0

    # Model A delay term is the mean latency of a unit of demanded work
    # (queueing plus execution), not the makespan: the trace has a fixed wall
    # duration, so the makespan is almost always identical for both runs and
    # would hide the responsiveness cost entirely.
    edp_a_dvfs = dvfs["energy_model_a_j"] * dvfs["mean_latency_s"]
    edp_a_base = base["energy_model_a_j"] * base["mean_latency_s"]
    edp_b_dvfs = e_b_dvfs * t_b_dvfs
    edp_b_base = e_b_base * t_b_base

    return {
        "shape": trace.shape,
        "trace": str(trace.path),
        "params": {
            "cooldown_cycles": trace.meta_int("cooldown_cycles"),
            "thresh_high": trace.meta_int("thresh_high"),
            "thresh_low": trace.meta_int("thresh_low"),
            "exit_perf": trace.meta_int("exit_perf"),
            "exit_save": trace.meta_int("exit_save"),
            "hysteresis_fix": trace.meta_int("hysteresis_fix"),
            "window_n": trace.meta_int("window_n"),
            "run_cycles": trace.meta_int("run_cycles"),
        },
        "assumptions": {
            "voltage_map_v": {f"0x{k:02x}": v for k, v in VOLTAGE_MAP_V.items()},
            "f_base_hz": F_BASE_HZ,
            "p_ref_w": P_REF_W,
            "leak_fraction_at_ref": LEAK_FRACTION_AT_REF,
            "leak_v_scale": LEAK_V_SCALE,
            "alpha_c_f": ALPHA_C,
            "i_leak_ref_a": I_LEAK_REF_A,
            "stall_during_transition": True,
        },
        "dvfs": {
            "energy_j": dvfs["energy_j"],
            "mean_power_w": dvfs["energy_j"] / dvfs["duration_s"],
            "work_units": dvfs["work_units"],
            "duration_s": dvfs["duration_s"],
            "transitions": dvfs["transitions"],
            "i2c_commands": trace.meta_int("i2c_commands", -1),
            "mmcm_commands": trace.meta_int("mmcm_commands", -1),
            "stall_s": dvfs["stall_s"],
            "stall_fraction": dvfs["stall_s"] / dvfs["duration_s"],
            "model_a": {
                "energy_j": dvfs["energy_model_a_j"],
                "completion_s": dvfs["completion_s"],
                "mean_backlog_units": dvfs["mean_backlog_units"],
                "peak_backlog_units": dvfs["peak_backlog_units"],
                "mean_queue_delay_s": dvfs["mean_queue_delay_s"],
                "mean_service_s": dvfs["mean_service_s"],
                "mean_latency_s": dvfs["mean_latency_s"],
                "edp_js": edp_a_dvfs,
            },
            "model_b": {
                "energy_j": e_b_dvfs,
                "completion_s": t_b_dvfs,
                "edp_js": edp_b_dvfs,
            },
        },
        "baseline_pinned_performance": {
            "energy_j": base["energy_j"],
            "mean_power_w": base["energy_j"] / base["duration_s"],
            "work_units": base["work_units"],
            "model_a": {
                "energy_j": base["energy_model_a_j"],
                "completion_s": base["completion_s"],
                "mean_backlog_units": base["mean_backlog_units"],
                "peak_backlog_units": base["peak_backlog_units"],
                "mean_queue_delay_s": base["mean_queue_delay_s"],
                "mean_service_s": base["mean_service_s"],
                "mean_latency_s": base["mean_latency_s"],
                "edp_js": edp_a_base,
            },
            "model_b": {
                "energy_j": e_b_base,
                "completion_s": t_b_base,
                "edp_js": edp_b_base,
            },
        },
        "comparison": {
            "demand_units": quota,
            "capacity_limited": capacity_limited,
            "residual_backlog_units": dvfs["residual_backlog_units"],
            "energy_saved_pct": pct_saving(dvfs["energy_j"], base["energy_j"]),
            "model_a": {
                "energy_saved_pct": pct_saving(dvfs["energy_model_a_j"],
                                               base["energy_model_a_j"]),
                "delay_increase_pct": pct_increase(dvfs["mean_latency_s"],
                                                   base["mean_latency_s"]),
                "latency_ratio": (dvfs["mean_latency_s"] / base["mean_latency_s"]
                                  if base["mean_latency_s"] else float("inf")),
                "makespan_increase_pct": pct_increase(dvfs["completion_s"],
                                                      base["completion_s"]),
                "edp_improvement_pct": pct_saving(edp_a_dvfs, edp_a_base),
            },
            "model_b": {
                "energy_saved_pct": pct_saving(e_b_dvfs, e_b_base),
                "delay_increase_pct": pct_increase(t_b_dvfs, t_b_base),
                "edp_improvement_pct": pct_saving(edp_b_dvfs, edp_b_base),
            },
        },
    }


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def format_report(res: dict) -> str:
    d, b, c = res["dvfs"], res["baseline_pinned_performance"], res["comparison"]
    p = res["params"]
    L = []
    L.append(f"Trace            : {res['trace']}")
    L.append(f"Workload shape   : {res['shape']}")
    L.append(f"Controller        : cooldown={p['cooldown_cycles']} cycles, "
             f"enter/exit Perf={p['thresh_high']}/{p['exit_perf']}, "
             f"enter/exit Save={p['thresh_low']}/{p['exit_save']}, "
             f"hysteresis_fix={p['hysteresis_fix']}")
    L.append(f"Simulated window : {d['duration_s']*1e6:.2f} us "
             f"({p['run_cycles']} base-clock cycles)")
    L.append("")
    L.append("                                   DVFS     no-DVFS (pinned Perf)")
    L.append(f"  mean power (W, normalised)  {d['mean_power_w']:9.4f}   {b['mean_power_w']:9.4f}")
    L.append(f"  energy over window (uJ)     {d['energy_j']*1e6:9.4f}   {b['energy_j']*1e6:9.4f}")
    L.append(f"  work demanded (kcycles)     {c['demand_units']/1e3:9.4f}   {c['demand_units']/1e3:9.4f}")
    L.append(f"  capacity provided (kcycles) {d['work_units']/1e3:9.4f}   {b['work_units']/1e3:9.4f}")
    L.append(f"  transitions                 {d['transitions']:9d}   {0:9d}")
    L.append(f"  time stalled in V/F change  {d['stall_fraction']*100:8.3f}%  {0.0:8.3f}%")
    L.append("")
    L.append("  Model A, live workload (demand queues; delay = mean latency of a work unit)")
    L.append(f"    energy (uJ)               {d['model_a']['energy_j']*1e6:9.4f}   "
             f"{b['model_a']['energy_j']*1e6:9.4f}")
    L.append(f"    mean queueing delay (ns)  {d['model_a']['mean_queue_delay_s']*1e9:9.2f}   "
             f"{b['model_a']['mean_queue_delay_s']*1e9:9.2f}")
    L.append(f"    mean execution time (ns)  {d['model_a']['mean_service_s']*1e9:9.2f}   "
             f"{b['model_a']['mean_service_s']*1e9:9.2f}")
    L.append(f"    mean latency (ns)         {d['model_a']['mean_latency_s']*1e9:9.2f}   "
             f"{b['model_a']['mean_latency_s']*1e9:9.2f}")
    L.append(f"    peak backlog (cycles)     {d['model_a']['peak_backlog_units']:9.1f}   "
             f"{b['model_a']['peak_backlog_units']:9.1f}")
    L.append(f"    makespan (us)             {d['model_a']['completion_s']*1e6:9.4f}   "
             f"{b['model_a']['completion_s']*1e6:9.4f}")
    L.append(f"    EDP (uJ*ns)               {d['model_a']['edp_js']*1e15:9.4f}   "
             f"{b['model_a']['edp_js']*1e15:9.4f}")
    L.append(f"    -> energy saved {c['model_a']['energy_saved_pct']:+.2f}%, "
             f"latency x{c['model_a']['latency_ratio']:.2f}, "
             f"EDP improvement {c['model_a']['edp_improvement_pct']:+.2f}%")
    L.append("")
    L.append("  Model B, fixed job (same total work available up front)")
    L.append(f"    energy (uJ)               {d['model_b']['energy_j']*1e6:9.4f}   "
             f"{b['model_b']['energy_j']*1e6:9.4f}")
    L.append(f"    completion time (us)      {d['model_b']['completion_s']*1e6:9.4f}   "
             f"{b['model_b']['completion_s']*1e6:9.4f}")
    L.append(f"    EDP (uJ*us)               {d['model_b']['edp_js']*1e12:9.4f}   "
             f"{b['model_b']['edp_js']*1e12:9.4f}")
    L.append(f"    -> energy saved {c['model_b']['energy_saved_pct']:+.2f}%, "
             f"delay {c['model_b']['delay_increase_pct']:+.2f}%, "
             f"EDP improvement {c['model_b']['edp_improvement_pct']:+.2f}%")
    L.append("")
    if c["capacity_limited"]:
        L.append("  NOTE: capacity-limited. The controller did not provide enough capacity")
        L.append("  for the demand it was given, so the Model A queue never drained "
                 f"({c['residual_backlog_units']:.0f} cycles of work left over). The Model A")
        L.append("  latency and EDP figures above therefore grow with the length of the")
        L.append("  observation window and should not be quoted as stable numbers.")
        L.append("")
    L.append("  All figures are modelled from simulated switching activity with the")
    L.append("  assumptions documented at the top of energy_model.py. Absolute watts")
    L.append("  are normalised to a 1.0 W Performance reference, not measured.")
    return "\n".join(L)


# ---------------------------------------------------------------------------
# Self-test: checks the integrator against results worked out by hand.
# ---------------------------------------------------------------------------
def selftest() -> int:
    import tempfile

    failures = 0

    def check(name: str, got: float, want: float, tol: float) -> None:
        nonlocal failures
        ok = abs(got - want) <= tol
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}: got {got:.9g}, want {want:.9g}")
        if not ok:
            failures += 1

    # Normalisation: the Performance point must dissipate exactly P_REF_W, split
    # between dynamic and static in the stated proportion.
    check("P(1.00 V, 100 MHz) == P_REF_W", p_total(1.00, 100e6), P_REF_W, 1e-12)
    check("static share at ref", p_static(1.00) / P_REF_W, LEAK_FRACTION_AT_REF, 1e-12)

    # A trace held in one state for a known time must integrate to P*t exactly.
    # 1000 ns at 0x60 / div 2 -> 0.90 V, 50 MHz.
    v, f, dur = 0.90, 50e6, 1000e-9
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "flat.csv"
        p.write_text(
            "# shape=selftest\n# cooldown_cycles=256\n# thresh_high=80\n"
            "# thresh_low=30\n# exit_perf=70\n# exit_save=35\n"
            "# hysteresis_fix=1\n# window_n=32\n# run_cycles=100\n"
            "time_ns,workload,workload_level,power_state,voltage_code,clock_div,"
            "i2c_cmd,mmcm_cmd,in_transition,event\n"
            "0,128,50,1,0x60,2,0,0,0,start\n"
            "1000,128,50,1,0x60,2,0,0,0,end\n")
        tr = Trace(p)
        run = integrate(tr, pinned=False)
        check("flat-trace energy == P*t", run["energy_j"], p_total(v, f) * dur, 1e-18)
        check("flat-trace work == f*t", run["work_units"], f * dur, 1e-9)
        check("flat-trace transitions", run["transitions"], 0, 0)

        base = integrate(tr, pinned=True)
        check("pinned energy == P_REF*t", base["energy_j"], P_REF_W * dur, 1e-18)
        check("pinned work == 100MHz*t", base["work_units"], F_BASE_HZ * dur, 1e-9)

        # Demand 128/255 at 100 MHz vs service 50 MHz: the queue must grow, and
        # the residue must be exactly the arithmetic difference.
        demand = (128 / 255) * F_BASE_HZ * dur
        check("demand units", run["demand_units"], demand, 1e-9)
        check("residual backlog", run["residual_backlog_units"],
              demand - f * dur, 1e-9)

        # Stalled interval: no work, but power still burned.
        q = Path(td) / "stall.csv"
        q.write_text(
            "# shape=selftest\n# cooldown_cycles=256\n# thresh_high=80\n"
            "# thresh_low=30\n# exit_perf=70\n# exit_save=35\n"
            "# hysteresis_fix=1\n# window_n=32\n# run_cycles=100\n"
            "time_ns,workload,workload_level,power_state,voltage_code,clock_div,"
            "i2c_cmd,mmcm_cmd,in_transition,event\n"
            "0,128,50,1,0x60,2,0,0,1,start\n"
            "1000,128,50,1,0x60,2,0,0,0,end\n")
        srun = integrate(Trace(q), pinned=False)
        check("stalled work == 0", srun["work_units"], 0.0, 1e-12)
        check("stalled energy == P*t", srun["energy_j"], p_total(v, f) * dur, 1e-18)
        check("stall time accounted", srun["stall_s"], dur, 1e-18)

    # Monotonicity sanity: lower voltage and frequency must cost less power.
    check("P(0.80,25M) < P(0.90,50M)",
          1.0 if p_total(0.80, 25e6) < p_total(0.90, 50e6) else 0.0, 1.0, 0)
    check("P(0.90,50M) < P(1.00,100M)",
          1.0 if p_total(0.90, 50e6) < p_total(1.00, 100e6) else 0.0, 1.0, 0)

    print(f"\n  energy_model selftest: {'ALL CHECKS PASSED' if not failures else f'{failures} CHECK(S) FAILED'}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("trace", nargs="?", help="CSV trace from tb/dvfs_trace_tb.sv")
    ap.add_argument("-j", "--json", help="write the full metric set as JSON")
    ap.add_argument("-q", "--quiet", action="store_true",
                    help="suppress the human-readable report")
    ap.add_argument("--selftest", action="store_true",
                    help="check the integrator against hand-worked values")
    ap.add_argument("--voltage-map",
                    help="override assumption 1, e.g. 0x80=1.00,0x60=0.85,0x40=0.70")
    args = ap.parse_args(argv)

    if args.voltage_map:
        set_voltage_map(parse_voltage_map(args.voltage_map))
    if args.selftest:
        return selftest()
    if not args.trace:
        ap.error("a trace path is required (or use --selftest)")

    res = analyse(Trace(Path(args.trace)))
    if not args.quiet:
        print(format_report(res))
    if args.json:
        Path(args.json).write_text(json.dumps(res, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

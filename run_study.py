#!/usr/bin/env python3
"""Drive the DVFS energy study: simulate, integrate, aggregate, plot.

    python3 run_study.py            # full study -> results/
    python3 run_study.py --gate     # short regression gate used by `make test`

Every sweep point is a real Icarus Verilog run of the unmodified controller
followed by energy_model.py integration of the resulting trace. No number in
results/ is typed in by hand.

Controller parameters that are RTL parameters (cooldown, thresholds, the
hysteresis exit levels, the decode variant) are set at compile time with -P, so
each distinct parameter set gets its own compile; the compiled binaries are
cached within a run. The workload shape and the trace path are runtime plusargs.

The simulator can be overridden for environments where it is not on PATH or
needs extra flags:

    IVERILOG="iverilog -B /path/to/ivl" VVP="vvp -M /path/to/lib" python3 run_study.py
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field, asdict
from pathlib import Path

import energy_model
from energy_model import Trace, analyse

REPO = Path(__file__).resolve().parent
RTL = sorted((REPO / "rtl").glob("*.sv"))
TRACE_TB = REPO / "tb" / "dvfs_trace_tb.sv"

# Controller defaults, matching the RTL parameter defaults. Any sweep states
# only what it changes from these.
DEFAULTS = {
    "COOLDOWN": 256,
    "THRESH_HIGH": 80,
    "THRESH_LOW": 30,
    "EXIT_PERF": 70,
    "EXIT_SAVE": 35,
    "HYSTERESIS_FIX": 1,
}

SHAPES = ["steady", "bursty", "ramp", "adversarial"]


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------
@dataclass
class Runner:
    outdir: Path
    iverilog: list[str] = field(default_factory=list)
    vvp: list[str] = field(default_factory=list)
    _cache: dict[tuple, Path] = field(default_factory=dict)
    builds: int = 0
    runs: int = 0

    def __post_init__(self) -> None:
        self.iverilog = shlex.split(os.environ.get("IVERILOG", "iverilog"))
        self.vvp = shlex.split(os.environ.get("VVP", "vvp"))
        for tool in (self.iverilog[0], self.vvp[0]):
            if shutil.which(tool) is None:
                sys.exit(f"error: '{tool}' not found on PATH. Install Icarus Verilog, "
                         "or set IVERILOG/VVP to point at it.")
        self.bindir = Path(tempfile.mkdtemp(prefix="dvfs_study_"))

    def binary(self, params: dict) -> Path:
        key = tuple(sorted(params.items()))
        if key in self._cache:
            return self._cache[key]
        out = self.bindir / ("sim_" + "_".join(f"{k}{v}" for k, v in key))
        cmd = [*self.iverilog, "-g2012", "-s", "dvfs_trace_tb", "-o", str(out)]
        for k, v in params.items():
            cmd += [f"-Pdvfs_trace_tb.{k}={v}"]
        cmd += [str(p) for p in RTL] + [str(TRACE_TB)]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            sys.exit(f"error: compile failed for {params}\n{proc.stderr}")
        self.builds += 1
        self._cache[key] = out
        return out

    def trace(self, shape: str, params: dict, tag: str) -> Trace:
        """Simulate one point and return the parsed trace."""
        full = {**DEFAULTS, **params}
        binary = self.binary(full)
        tracedir = self.outdir / "traces"
        tracedir.mkdir(parents=True, exist_ok=True)
        csv_path = tracedir / f"{tag}.csv"
        cmd = [*self.vvp, str(binary), f"+SHAPE={shape}", f"+CSV={csv_path}"]
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=REPO)
        if proc.returncode != 0 or not csv_path.exists():
            sys.exit(f"error: simulation failed for {tag}\n{proc.stdout}\n{proc.stderr}")
        self.runs += 1
        return Trace(csv_path)


def point(runner: Runner, shape: str, params: dict, tag: str) -> dict:
    """Simulate, integrate, and flatten the metrics that the sweeps report."""
    res = analyse(runner.trace(shape, params, tag))
    d, b, c = res["dvfs"], res["baseline_pinned_performance"], res["comparison"]
    flat = {
        "tag": tag,
        "shape": shape,
        "cooldown_cycles": res["params"]["cooldown_cycles"],
        "thresh_high": res["params"]["thresh_high"],
        "thresh_low": res["params"]["thresh_low"],
        "exit_perf": res["params"]["exit_perf"],
        "exit_save": res["params"]["exit_save"],
        "hysteresis_fix": res["params"]["hysteresis_fix"],
        "hysteresis_width": res["params"]["thresh_high"] - res["params"]["exit_perf"],
        "transitions": d["transitions"],
        "i2c_commands": d["i2c_commands"],
        "mmcm_commands": d["mmcm_commands"],
        "stall_fraction": d["stall_fraction"],
        "dvfs_energy_uj": d["energy_j"] * 1e6,
        "baseline_energy_uj": b["energy_j"] * 1e6,
        "dvfs_mean_power_w": d["mean_power_w"],
        "energy_saved_pct": c["energy_saved_pct"],
        "capacity_limited": c["capacity_limited"],
        "residual_backlog_cycles": c["residual_backlog_units"],
        "demand_cycles": c["demand_units"],
        "unfinished_demand_pct": (100.0 * c["residual_backlog_units"] / c["demand_units"]
                                 if c["demand_units"] else 0.0),
        "a_mean_latency_ns": d["model_a"]["mean_latency_s"] * 1e9,
        "a_baseline_latency_ns": b["model_a"]["mean_latency_s"] * 1e9,
        "a_latency_ratio": c["model_a"]["latency_ratio"],
        "a_peak_backlog_cycles": d["model_a"]["peak_backlog_units"],
        "a_edp_improvement_pct": c["model_a"]["edp_improvement_pct"],
        "b_delay_increase_pct": c["model_b"]["delay_increase_pct"],
        "b_energy_saved_pct": c["model_b"]["energy_saved_pct"],
        "b_edp_improvement_pct": c["model_b"]["edp_improvement_pct"],
    }
    return flat


# ---------------------------------------------------------------------------
# Experiments
# ---------------------------------------------------------------------------
def exp_shapes(runner: Runner) -> list[dict]:
    """Where does DVFS win, and where does it lose? Both decodes, all shapes."""
    rows = []
    for fix in (1, 0):
        for shape in SHAPES:
            rows.append(point(runner, shape, {"HYSTERESIS_FIX": fix},
                              f"shape_{shape}_fix{fix}"))
    return rows


def exp_cooldown(runner: Runner) -> list[dict]:
    """Chattering versus responsiveness, on the shape that provokes chattering."""
    rows = []
    for fix in (1, 0):
        for cd in (8, 16, 32, 64, 128, 256, 512, 1024, 2048):
            rows.append(point(runner, "adversarial",
                              {"COOLDOWN": cd, "HYSTERESIS_FIX": fix},
                              f"cooldown_{cd}_fix{fix}"))
    return rows


def exp_hysteresis(runner: Runner) -> list[dict]:
    """Hysteresis width. With the legacy decode this sweep must come out flat."""
    rows = []
    for fix in (1, 0):
        for w in (0, 2, 4, 6, 8, 10, 15, 20):
            rows.append(point(runner, "adversarial",
                              {"EXIT_PERF": DEFAULTS["THRESH_HIGH"] - w,
                               "EXIT_SAVE": DEFAULTS["THRESH_LOW"] + w,
                               "HYSTERESIS_FIX": fix},
                              f"hyst_w{w}_fix{fix}"))
    return rows


def exp_thresholds(runner: Runner) -> list[dict]:
    """Are the profile thresholds consistent with the capacity each profile gives?

    Balanced is selected for demand up to THRESH_HIGH=80% but provides only 50%
    of peak throughput, and Power-Save is selected below 30% but provides 25%.
    Sustained demand in either gap cannot be served. The capacity-consistent
    variant selects each profile only where that profile can keep up.
    """
    consistent = {"THRESH_HIGH": 45, "THRESH_LOW": 20,
                  "EXIT_PERF": 35, "EXIT_SAVE": 25}
    rows = []
    for shape in ("steady", "bursty"):
        rows.append(point(runner, shape, {}, f"thresh_asdesigned_{shape}"))
        rows.append(point(runner, shape, consistent, f"thresh_consistent_{shape}"))
    return rows


def exp_voltage_sensitivity(runner: Runner) -> list[dict]:
    """How much of the conclusion rests on the assumed voltage mapping?

    Pure post-processing: the same traces are re-integrated with a more
    aggressive regulator table. No new simulation, and the Performance rail is
    held at V_REF so the normalisation is untouched.
    """
    baseline_map = dict(energy_model.VOLTAGE_MAP_V)
    rows = []
    try:
        for v_bal, v_min in ((0.90, 0.80), (0.85, 0.75), (0.80, 0.70),
                             (0.75, 0.65), (0.70, 0.60), (0.65, 0.55)):
            energy_model.set_voltage_map({0x80: 1.00, 0x60: v_bal, 0x40: v_min})
            for shape in ("steady", "bursty"):
                tr = Trace(runner.outdir / "traces" / f"shape_{shape}_fix1.csv")
                res = analyse(tr)
                rows.append({
                    "shape": shape,
                    "v_balanced": v_bal,
                    "v_powersave": v_min,
                    "energy_saved_pct": res["comparison"]["energy_saved_pct"],
                    "b_delay_increase_pct": res["comparison"]["model_b"]["delay_increase_pct"],
                    "b_edp_improvement_pct": res["comparison"]["model_b"]["edp_improvement_pct"],
                })
    finally:
        energy_model.set_voltage_map(baseline_map)
    return rows


# ---------------------------------------------------------------------------
# Figures
# ---------------------------------------------------------------------------
def make_figures(study: dict, outdir: Path) -> list[Path]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    MODELLED = ("modelled from simulated switching activity; "
                "absolute power normalised to a 1.0 W Performance reference")
    written = []

    def finish(fig, path: Path, note: str = MODELLED, rect=(0, 0, 1, 0.95)):
        fig.tight_layout(rect=rect)
        # Negative y keeps the provenance note clear of the x-axis labels; the
        # tight bounding box on save expands to include it.
        fig.text(0.5, -0.03, note, ha="center", va="top", fontsize=7,
                 color="0.35", style="italic")
        fig.savefig(path, dpi=150, bbox_inches="tight")
        plt.close(fig)
        written.append(path)

    # --- Figure 1: per-shape energy, delay and EDP -------------------------
    rows = [r for r in study["shapes"] if r["hysteresis_fix"] == 1]
    shapes = [r["shape"] for r in rows]
    x = range(len(shapes))
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.2))

    ax1.bar([i - 0.2 for i in x], [r["energy_saved_pct"] for r in rows], 0.4,
            label="energy saved", color="#2c7fb8")
    ax1.bar([i + 0.2 for i in x], [r["b_delay_increase_pct"] for r in rows], 0.4,
            label="delay increase (Model B)", color="#d95f0e")
    ax1.axhline(0, color="0.3", lw=0.8)
    ax1.set_xticks(list(x))
    ax1.set_xticklabels(shapes)
    ax1.set_ylabel("% versus no-DVFS baseline")
    ax1.set_title("Energy saved and the delay it costs")
    ax1.legend(fontsize=8)
    for i, r in enumerate(rows):
        ax1.annotate(f"{r['energy_saved_pct']:.0f}%", (i - 0.2, r["energy_saved_pct"]),
                     ha="center", va="bottom", fontsize=8)

    # Capacity-limited points are hatched: their Model A figures depend on the
    # length of the run, so the bar is drawn but visibly qualified.
    hatches = ["//" if r["capacity_limited"] else "" for r in rows]
    bars_b = ax2.bar([i - 0.2 for i in x], [r["b_edp_improvement_pct"] for r in rows],
                     0.4, label="EDP improvement (Model B, fixed job)", color="#31a354")
    bars_a = ax2.bar([i + 0.2 for i in x], [r["a_edp_improvement_pct"] for r in rows],
                     0.4, label="EDP improvement (Model A, live workload)",
                     color="#756bb1")
    for bar, h in zip(bars_a, hatches):
        bar.set_hatch(h)
        bar.set_edgecolor("#a50f15" if h else "none")
    ax2.axhline(0, color="0.3", lw=0.8)
    ax2.set_yscale("symlog", linthresh=10)
    ax2.set_xticks(list(x))
    ax2.set_xticklabels([s + ("\n(capacity limited)" if h else "")
                         for s, h in zip(shapes, hatches)])
    ax2.set_ylabel("% improvement (symlog, negative = worse)")
    ax2.set_title("Energy-delay product versus no-DVFS")
    ax2.legend(fontsize=8, loc="lower left")
    fig.suptitle("DVFS versus pinned Performance, by workload shape "
                 "(hysteresis active)", fontsize=12)
    finish(fig, outdir / "fig1_workload_shapes.png")

    # --- Figure 2: cooldown sweep -----------------------------------------
    fig, ax = plt.subplots(figsize=(8, 4.6))
    ax2 = ax.twinx()
    for fix, colour, style in ((1, "#2c7fb8", "-o"), (0, "#a50f15", "--s")):
        rs = sorted([r for r in study["cooldown"] if r["hysteresis_fix"] == fix],
                    key=lambda r: r["cooldown_cycles"])
        cds = [r["cooldown_cycles"] for r in rs]
        label = "hysteresis active" if fix else "legacy decode (hysteresis dead)"
        ax.plot(cds, [r["transitions"] for r in rs], style, color=colour,
                label=f"transitions, {label}")
        ax2.plot(cds, [r["a_latency_ratio"] for r in rs], style, color=colour,
                 alpha=0.45, mfc="none",
                 label=f"latency vs baseline, {label}")
    ax.set_xscale("log", base=2)
    ax.set_xlabel("COOLDOWN_CYCLES")
    ax.set_ylabel("power-state transitions in 24k cycles")
    ax2.set_yscale("log")
    ax2.set_ylabel("mean latency, multiple of baseline")
    ax.set_title("Cooldown: chattering versus responsiveness (adversarial workload)")
    h1, l1 = ax.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    ax.legend(h1 + h2, l1 + l2, fontsize=7, loc="center left")
    finish(fig, outdir / "fig2_cooldown_sweep.png")

    # --- Figure 3: hysteresis width ---------------------------------------
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.2))
    for fix, colour, style in ((1, "#2c7fb8", "-o"), (0, "#a50f15", "--s")):
        rs = sorted([r for r in study["hysteresis"] if r["hysteresis_fix"] == fix],
                    key=lambda r: r["hysteresis_width"])
        w = [r["hysteresis_width"] for r in rs]
        label = "hysteresis active" if fix else "legacy decode (exit tests unreachable)"
        ax1.plot(w, [r["transitions"] for r in rs], style, color=colour, label=label)
        ax2.plot(w, [r["b_edp_improvement_pct"] for r in rs], style, color=colour,
                 label=label)
    ax1.set_xlabel("hysteresis width (percentage points)")
    ax1.set_ylabel("power-state transitions in 24k cycles")
    ax1.set_title("Widening hysteresis suppresses chattering")
    ax1.legend(fontsize=8)
    ax2.set_xlabel("hysteresis width (percentage points)")
    ax2.set_ylabel("EDP improvement, % (Model B)")
    ax2.axhline(0, color="0.3", lw=0.8)
    ax2.set_title("...and recovers most of the EDP it was losing")
    ax2.legend(fontsize=8)
    fig.suptitle("Hysteresis width sweep, adversarial workload. The flat line is the "
                 "defect:\nwith the legacy decode the exit thresholds have no effect at all.",
                 fontsize=10)
    finish(fig, outdir / "fig3_hysteresis_width.png", rect=(0, 0, 1, 0.90))

    # --- Figure 4: modelled power timeline --------------------------------
    tr = Trace(outdir / "traces" / "shape_bursty_fix1.csv")
    t0 = tr.rows[0]["t_s"]
    ts = [(r["t_s"] - t0) * 1e6 for r in tr.rows]
    pw = [energy_model.p_total(energy_model.VOLTAGE_MAP_V[r["vcode"]],
                               energy_model.freq_hz(r["div"])) for r in tr.rows]
    lvl = [r["level"] for r in tr.rows]
    fig, (axp, axl) = plt.subplots(2, 1, figsize=(9, 5), sharex=True,
                                   gridspec_kw={"height_ratios": [2, 1]})
    axp.step(ts, pw, where="post", lw=0.9, color="#2c7fb8", label="DVFS")
    axp.axhline(energy_model.P_REF_W, color="#a50f15", ls="--", lw=1.0,
                label="pinned Performance (no DVFS)")
    axp.set_ylabel("modelled power (W, normalised)")
    axp.legend(fontsize=8, loc="center right")
    axp.set_title("Modelled instantaneous power, bursty workload")

    # Inset on the first scale-up. The intermediate step is the safe ordering:
    # the rail rises before the clock does, so the controller briefly pays the
    # higher voltage at the lower frequency. That cost is in the energy figures.
    first_up = next((i for i, r in enumerate(tr.rows) if r["state"] == 2), None)
    if first_up is not None:
        t_mid = (tr.rows[first_up]["t_s"] - t0) * 1e6
        ins = axp.inset_axes([0.30, 0.20, 0.22, 0.40])
        ins.step(ts, pw, where="post", lw=0.9, color="#2c7fb8")
        ins.set_xlim(t_mid - 1.2, t_mid + 0.6)
        ins.set_ylim(min(pw) - 0.05, 1.08)
        ins.tick_params(labelsize=6)
        ins.set_title("first scale-up:\nvoltage before clock", fontsize=6.5)
        axp.indicate_inset_zoom(ins, edgecolor="0.5")
    axl.plot(ts, lvl, lw=0.8, color="0.35")
    axl.axhline(DEFAULTS["THRESH_HIGH"], color="#d95f0e", ls=":", lw=0.9,
                label=f"enter Performance ({DEFAULTS['THRESH_HIGH']}%)")
    axl.axhline(DEFAULTS["THRESH_LOW"], color="#31a354", ls=":", lw=0.9,
                label=f"enter Power-Save ({DEFAULTS['THRESH_LOW']}%)")
    axl.set_ylabel("workload level (%)")
    axl.set_xlabel("time (us)")
    axl.legend(fontsize=7, loc="center right")
    finish(fig, outdir / "fig4_power_timeline.png")

    return written


# ---------------------------------------------------------------------------
# Regression gate
# ---------------------------------------------------------------------------
# Each threshold is a margin around a value this study actually measured, so a
# change in the RTL or the model that moves a headline number has to be looked
# at rather than sliding through. The measured value is quoted beside each.
GATES = [
    # (description, key, comparison, limit, measured)
    ("bursty energy saved, fixed time",  "energy_saved_pct",      ">=", 55.0,  60.17),
    # The fixed-work saving is bracketed rather than floored. It is the newer and
    # more fragile of the two energy numbers, it is an order of magnitude smaller
    # than the fixed-time figure, and it is the one the README's headline rests
    # on, so drift in either direction should be looked at.
    ("bursty energy saved, fixed work",  "b_energy_saved_pct",    ">=", 3.0,   4.54),
    ("bursty energy saved, fixed work",  "b_energy_saved_pct",    "<=", 6.0,   4.54),
    ("bursty Model B delay increase",    "b_delay_increase_pct",  "<=", 140.0, 133.87),
    ("bursty Model B EDP improvement",   "b_edp_improvement_pct", ">=", -130.0, -123.25),
]


def gate(runner: Runner) -> int:
    """Short check for `make test`: three simulations and a handful of bounds."""
    failures = 0

    def report(name: str, ok: bool, detail: str) -> None:
        nonlocal failures
        print(f"[GATE] {'PASS' if ok else 'FAIL'}  {name}: {detail}")
        if not ok:
            failures += 1

    bursty = point(runner, "bursty", {}, "gate_bursty")
    for desc, key, cmp_op, limit, measured in GATES:
        got = bursty[key]
        ok = got >= limit if cmp_op == ">=" else got <= limit
        report(desc, ok, f"{got:+.2f}% {cmp_op} {limit:+.2f}% (study measured {measured:+.2f}%)")

    # The hysteresis fix must keep suppressing chattering on the adversarial
    # workload, and the legacy decode must keep reproducing it: without both
    # ends the before/after comparison in the README would be unsupported.
    adv_fixed = point(runner, "adversarial", {"HYSTERESIS_FIX": 1}, "gate_adv_fix1")
    report("adversarial transitions with hysteresis active",
           adv_fixed["transitions"] <= 4,
           f"{adv_fixed['transitions']} <= 4 (study measured 1)")

    adv_legacy = point(runner, "adversarial", {"HYSTERESIS_FIX": 0}, "gate_adv_fix0")
    report("adversarial transitions with legacy decode",
           adv_legacy["transitions"] >= 40,
           f"{adv_legacy['transitions']} >= 40 (study measured 60)")

    # The central methodological claim of the study is that the two energy
    # framings disagree in *sign* on the defective decode: chattering spends more
    # time in low-power states, so it burns less energy per second, while
    # completing less work and paying sixty transition costs, so it burns more
    # energy per unit of work. Energy alone therefore reports a bug as an
    # improvement. Both signs are asserted, because the claim is only as good as
    # the measurement behind it.
    report("legacy decode still looks better on fixed-time energy",
           adv_legacy["energy_saved_pct"] > 0,
           f"{adv_legacy['energy_saved_pct']:+.2f}% > 0 (study measured +30.66%)")
    report("legacy decode still costs energy per unit of work",
           adv_legacy["b_energy_saved_pct"] < 0,
           f"{adv_legacy['b_energy_saved_pct']:+.2f}% < 0 (study measured -4.35%)")

    print(f"[GATE] {'ALL GATES PASSED' if not failures else f'{failures} GATE(S) FAILED'}")
    return 1 if failures else 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def write_summary_csv(study: dict, path: Path) -> None:
    rows = [r for name in ("shapes", "cooldown", "hysteresis", "thresholds")
            for r in study[name] for r in [dict(r, experiment=name)]]
    cols = ["experiment"] + [c for c in rows[0] if c != "experiment"]
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def write_markdown_tables(study: dict, path: Path) -> None:
    """Emit the README tables, so no figure in the README is typed by hand.

    The README quotes these tables verbatim; regenerate with `make study`.
    """
    L: list[str] = []
    L.append("<!-- Generated by run_study.py. Do not edit by hand; run `make study`. -->")
    L.append("")

    def fmt_flag(r: dict) -> str:
        """Attach the unfinished-work caveat to the row it applies to."""
        if not r["capacity_limited"]:
            return "-"
        return f"capacity-limited: {r['unfinished_demand_pct']:.0f}% of demand unfinished"

    # Both energy columns are given together and labelled, because they differ by
    # up to a factor of thirteen and quoting either one alone is misleading.
    # "Fixed time" is energy over the identical simulated window, during which
    # the DVFS run may deliver less work than the baseline; "fixed job" is the
    # energy to complete the same amount of work. Neither is wrong, but the
    # fixed-time figure is the flattering one and must not travel unlabelled.
    L.append("### Headline: DVFS versus pinned Performance, by workload shape")
    L.append("")
    L.append("| Workload | Transitions | Energy saved, fixed time | "
             "Energy saved, fixed job (Model B) | Delay cost (Model B) | "
             "EDP (Model B) | Mean latency (Model A) | Note |")
    L.append("|---|---:|---:|---:|---:|---:|---:|---|")
    for r in [r for r in study["shapes"] if r["hysteresis_fix"] == 1]:
        L.append(f"| {r['shape']} | {r['transitions']} | "
                 f"{r['energy_saved_pct']:+.1f}% | {r['b_energy_saved_pct']:+.1f}% | "
                 f"{r['b_delay_increase_pct']:+.1f}% | "
                 f"{r['b_edp_improvement_pct']:+.1f}% | "
                 f"x{r['a_latency_ratio']:.1f} | {fmt_flag(r)} |")
    L.append("")

    L.append("### The hysteresis defect, measured (adversarial workload)")
    L.append("")
    L.append("| Target-state decode | Transitions | Energy saved, fixed time | "
             "Energy saved, fixed job | EDP (Model B) | Mean latency (Model A) | Note |")
    L.append("|---|---:|---:|---:|---:|---:|---|")
    for fix, name in ((0, "legacy (exit tests unreachable)"), (1, "hysteresis active")):
        r = next(r for r in study["shapes"]
                 if r["shape"] == "adversarial" and r["hysteresis_fix"] == fix)
        L.append(f"| {name} | {r['transitions']} | {r['energy_saved_pct']:+.1f}% | "
                 f"{r['b_energy_saved_pct']:+.1f}% | "
                 f"{r['b_edp_improvement_pct']:+.1f}% | x{r['a_latency_ratio']:.1f} | "
                 f"{fmt_flag(r)} |")
    L.append("")

    L.append("### Are the profile thresholds consistent with the capacity each profile provides?")
    L.append("")
    L.append("| Workload | Thresholds | Energy saved, fixed time | Mean latency (Model A) | "
             "Work left unfinished | Note |")
    L.append("|---|---|---:|---:|---:|---|")
    for r in study["thresholds"]:
        kind = "as designed" if r["tag"].startswith("thresh_asdesigned") else "capacity-consistent"
        L.append(f"| {r['shape']} | {kind} ({r['thresh_high']}/{r['thresh_low']}) | "
                 f"{r['energy_saved_pct']:+.1f}% | x{r['a_latency_ratio']:.1f} | "
                 f"{r['residual_backlog_cycles']:.0f} cycles | {fmt_flag(r)} |")
    L.append("")

    L.append("### Sensitivity to the assumed voltage mapping")
    L.append("")
    L.append("| Balanced rail | Power-Save rail | Energy saved, fixed time (steady) | "
             "EDP (steady, Model B) | Energy saved, fixed time (bursty) | "
             "EDP (bursty, Model B) |")
    L.append("|---:|---:|---:|---:|---:|---:|")
    by_v: dict[tuple, dict] = {}
    for r in study["voltage_sensitivity"]:
        by_v.setdefault((r["v_balanced"], r["v_powersave"]), {})[r["shape"]] = r
    for (v_bal, v_min), d in by_v.items():
        s, b = d["steady"], d["bursty"]
        L.append(f"| {v_bal:.2f} V | {v_min:.2f} V | {s['energy_saved_pct']:+.1f}% | "
                 f"{s['b_edp_improvement_pct']:+.1f}% | {b['energy_saved_pct']:+.1f}% | "
                 f"{b['b_edp_improvement_pct']:+.1f}% |")
    L.append("")
    path.write_text("\n".join(L))


def check_readme(tables: Path, readme: Path) -> int:
    """Assert every generated table row appears verbatim in the README.

    The README quotes the tables that run_study.py generates. A number that was
    edited, mistyped or left behind after a re-run is exactly the kind of error
    that would undermine the whole study, so it is checked mechanically rather
    than by eye.
    """
    def norm(line: str) -> str:
        return " ".join(line.replace("*", "").split())

    if not tables.exists():
        print(f"[README] SKIP: {tables} not present; run `make study` first")
        return 0

    have = {norm(l) for l in readme.read_text(encoding="utf-8").splitlines()}
    missing = [l for l in tables.read_text(encoding="utf-8").splitlines()
               if l.strip().startswith("|")
               and not l.strip().startswith("|---")
               and norm(l) not in have]

    for l in missing:
        print(f"[README] FAIL missing row: {l.strip()}")
    if missing:
        print(f"[README] {len(missing)} generated table row(s) are not in the README. "
              "Copy them from results/results_tables.md.")
        return 1
    print("[README] PASS: every generated table row appears in the README")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-o", "--outdir", default=str(REPO / "results"))
    ap.add_argument("--gate", action="store_true",
                    help="run the short regression gate instead of the full study")
    ap.add_argument("--check-readme", action="store_true",
                    help="verify the README quotes the generated tables unaltered")
    ap.add_argument("--no-figures", action="store_true")
    args = ap.parse_args(argv)

    outdir = Path(args.outdir)
    if args.check_readme:
        return check_readme(outdir / "results_tables.md", REPO / "README.md")

    outdir.mkdir(parents=True, exist_ok=True)
    runner = Runner(outdir=outdir)

    if args.gate:
        return gate(runner)

    study: dict = {"assumptions": None}
    print("running workload-shape experiment ...")
    study["shapes"] = exp_shapes(runner)
    print("running cooldown sweep ...")
    study["cooldown"] = exp_cooldown(runner)
    print("running hysteresis-width sweep ...")
    study["hysteresis"] = exp_hysteresis(runner)
    print("running threshold-consistency experiment ...")
    study["thresholds"] = exp_thresholds(runner)
    print("re-integrating traces for voltage-map sensitivity ...")
    study["voltage_sensitivity"] = exp_voltage_sensitivity(runner)

    # Record the assumptions alongside the numbers they produced.
    sample = analyse(Trace(outdir / "traces" / "shape_bursty_fix1.csv"))
    study["assumptions"] = sample["assumptions"]
    study["provenance"] = {
        "simulator": " ".join(runner.iverilog),
        "compiles": runner.builds,
        "simulations": runner.runs,
        "run_cycles": sample["params"]["run_cycles"],
        "note": "All values are modelled from RTL-simulated switching activity. "
                "No measured silicon or post-implementation power analysis.",
    }

    (outdir / "study.json").write_text(json.dumps(study, indent=2, default=str))
    write_summary_csv(study, outdir / "summary.csv")
    write_markdown_tables(study, outdir / "results_tables.md")
    print(f"wrote {outdir/'study.json'} and {outdir/'summary.csv'} "
          f"({runner.runs} simulations, {runner.builds} compiles)")

    if not args.no_figures:
        for p in make_figures(study, outdir):
            print(f"wrote {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

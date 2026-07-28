# DVFS Controller - test/simulation Makefile
#
#   make            # compile + run the self-checking testbench (Icarus Verilog)
#   make test       # CI gate: functional checks + energy model + regression bounds
#   make wave       # run, then open the VCD in GTKWave
#   make vivado     # run the testbench in Vivado xsim via run_sim.tcl
#   make model      # run the Python cycle-accurate reference model
#   make lint       # syntax/elaboration check only (no run)
#
#   make trace      # simulate one workload shape and write a CSV trace
#   make energy     # trace + energy/EDP report against the no-DVFS baseline
#   make selftest   # check the energy model against hand-worked values
#   make gate       # energy regression bounds only
#   make study      # full sweep: all shapes, cooldown, hysteresis + figures
#   make readme-check  # verify the README quotes the generated tables unaltered
#
#   make clean      # remove generated artifacts

# ---- Tools (override on the command line, e.g. `make IVERILOG=/path/iverilog`) ----
IVERILOG ?= iverilog
VVP      ?= vvp
GTKWAVE  ?= gtkwave
VIVADO   ?= vivado
PYTHON   ?= python3

IVFLAGS  ?= -g2012 -Wall

# ---- Sources ----
RTL       := $(wildcard rtl/*.sv)
TB        := tb/dvfs_tb.sv
SRCS      := $(RTL) $(TB)
TOP       := dvfs_tb

TRACE_TB  := tb/dvfs_trace_tb.sv
TRACE_TOP := dvfs_trace_tb

# ---- Generated files ----
SIM_BIN   := dvfs_sim
TRACE_BIN := dvfs_sim_trace
VCD       := dump.vcd

# ---- Energy study ----
RESULTS   := results
SHAPE     ?= bursty
TRACE_CSV := $(RESULTS)/traces/$(SHAPE).csv

.PHONY: all sim test wave vivado model lint clean trace energy selftest gate study readme-check

all: sim

# Compile + run; prints the [CHK] PASS/FAIL lines and the final summary.
sim: $(SIM_BIN)
	$(VVP) $(SIM_BIN)

$(SIM_BIN): $(SRCS)
	$(IVERILOG) $(IVFLAGS) -s $(TOP) -o $@ $(SRCS)

# CI gate. Three things must hold: the functional testbench passes, the energy
# model still agrees with its hand-worked values, and the headline energy
# numbers stay within the bounds measured by the study. Any one failing fails
# the build.
test: $(SIM_BIN)
	@$(VVP) $(SIM_BIN) | tee sim.log
	@if grep -q "CHECK(S) FAILED" sim.log; then \
		echo "RESULT: FAILED (functional)"; exit 1; \
	elif grep -q "ALL CHECKS PASSED" sim.log; then \
		echo "RESULT: functional checks PASSED"; \
	else \
		echo "RESULT: UNKNOWN (no summary line found)"; exit 2; \
	fi
	@echo
	@$(MAKE) --no-print-directory selftest
	@echo
	@$(MAKE) --no-print-directory gate
	@echo
	@$(MAKE) --no-print-directory readme-check
	@echo "RESULT: PASSED (functional + energy model + energy regression + README)"

# ---- Energy study ---------------------------------------------------------
# Simulate one workload shape and dump the CSV trace the energy model reads.
# Override the shape with e.g. `make trace SHAPE=adversarial`.
$(TRACE_BIN): $(RTL) $(TRACE_TB)
	$(IVERILOG) $(IVFLAGS) -s $(TRACE_TOP) -o $@ $(RTL) $(TRACE_TB)

trace: $(TRACE_BIN)
	@mkdir -p $(RESULTS)/traces
	$(VVP) $(TRACE_BIN) +SHAPE=$(SHAPE) +CSV=$(TRACE_CSV)

# Energy, performance cost and EDP for one shape against the no-DVFS baseline.
energy: trace
	@echo
	$(PYTHON) energy_model.py $(TRACE_CSV)

# Check the integrator against values worked out by hand.
selftest:
	$(PYTHON) energy_model.py --selftest

# Energy regression bounds. Simulates the configurations it checks, so it needs
# no committed results to compare against.
gate:
	$(PYTHON) run_study.py --gate

# The full study: every sweep point simulated, then aggregated and plotted.
# Re-running this can move the numbers the README quotes; `make readme-check`
# (part of `make test`) is what catches a README that was not updated with them.
study:
	$(PYTHON) run_study.py

# The README quotes results/results_tables.md verbatim. Fail if it has drifted.
readme-check:
	$(PYTHON) run_study.py --check-readme

# Run and open the waveform.
wave: sim
	$(GTKWAVE) $(VCD) &

# Run the same testbench under Vivado xsim (writes dvfs_sim.vcd).
vivado:
	$(VIVADO) -mode batch -source run_sim.tcl

# Cycle-accurate reference model (no Verilog simulator required).
model:
	$(PYTHON) ref_model.py orig
	@echo
	$(PYTHON) ref_model.py fixed

# Syntax / elaboration check only, for both testbenches.
lint:
	$(IVERILOG) $(IVFLAGS) -t null -s $(TOP) $(SRCS)
	$(IVERILOG) $(IVFLAGS) -t null -s $(TRACE_TOP) $(RTL) $(TRACE_TB)
	@echo "lint: OK"

clean:
	rm -f $(SIM_BIN) $(TRACE_BIN) $(VCD) dvfs_sim.vcd sim.log
	rm -rf vivado_project .Xil *.jou *.log
	rm -rf $(RESULTS)/traces __pycache__

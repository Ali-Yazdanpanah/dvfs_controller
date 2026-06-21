# DVFS Controller - test/simulation Makefile
#
#   make            # compile + run the self-checking testbench (Icarus Verilog)
#   make test       # same, but exits non-zero if any check FAILs (for CI)
#   make wave       # run, then open the VCD in GTKWave
#   make vivado     # run the testbench in Vivado xsim via run_sim.tcl
#   make model      # run the Python cycle-accurate reference model
#   make lint       # syntax/elaboration check only (no run)
#   make clean      # remove generated artifacts

# ---- Tools (override on the command line, e.g. `make IVERILOG=/path/iverilog`) ----
IVERILOG ?= iverilog
VVP      ?= vvp
GTKWAVE  ?= gtkwave
VIVADO   ?= vivado
PYTHON   ?= python3

IVFLAGS  ?= -g2012 -Wall

# ---- Sources ----
RTL      := $(wildcard rtl/*.sv)
TB       := tb/dvfs_tb.sv
SRCS     := $(RTL) $(TB)
TOP      := dvfs_tb

# ---- Generated files ----
SIM_BIN  := dvfs_sim
VCD      := dump.vcd

.PHONY: all sim test wave vivado model lint clean

all: sim

# Compile + run; prints the [CHK] PASS/FAIL lines and the final summary.
sim: $(SIM_BIN)
	$(VVP) $(SIM_BIN)

$(SIM_BIN): $(SRCS)
	$(IVERILOG) $(IVFLAGS) -s $(TOP) -o $@ $(SRCS)

# CI-friendly: fail the build if the testbench reports any failed checks.
test: $(SIM_BIN)
	@$(VVP) $(SIM_BIN) | tee sim.log
	@if grep -q "CHECK(S) FAILED" sim.log; then \
		echo "RESULT: FAILED"; exit 1; \
	elif grep -q "ALL CHECKS PASSED" sim.log; then \
		echo "RESULT: PASSED"; \
	else \
		echo "RESULT: UNKNOWN (no summary line found)"; exit 2; \
	fi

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

# Syntax / elaboration check only.
lint:
	$(IVERILOG) $(IVFLAGS) -t null -s $(TOP) $(SRCS)
	@echo "lint: OK"

clean:
	rm -f $(SIM_BIN) $(VCD) dvfs_sim.vcd sim.log
	rm -rf vivado_project .Xil *.jou *.log

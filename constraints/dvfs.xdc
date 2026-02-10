# DVFS Controller - Clock constraints (Vivado)
# 100 MHz system clock.

create_clock -period 10.000 -name clk [get_ports clk]

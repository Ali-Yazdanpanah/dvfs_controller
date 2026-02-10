# Vivado simulation script: DVFS Controller
# Usage: vivado -mode batch -source run_sim.tcl

set proj_dir [file dirname [info script]]
set proj_name "dvfs_controller"

create_project $proj_name $proj_dir/vivado_project -part xc7a35tcpg236-1 -force
set_property target_language Verilog [current_project]

add_files [glob -nocomplain $proj_dir/rtl/*.sv]
add_files -fileset sim_1 $proj_dir/tb/dvfs_tb.sv
set_property top dvfs_tb [get_fileset sim_1]

# Write VCD to project folder (use forward slashes for plusarg)
set vcd_output [file normalize $proj_dir/dvfs_sim.vcd]
regsub -all {\\} $vcd_output {/} vcd_output
set_property -name {xsim.simulate.xsim.more_options} -value [list -testplusarg "DUMPFILE=$vcd_output"] -objects [get_filesets sim_1]

launch_simulation -simset sim_1 -mode behavioral
run all
set vcd_dir [pwd]
close_sim

puts "\n=========================================="
puts "Simulation complete."
puts "Waveform (VCD): $proj_dir/dvfs_sim.vcd"
puts "Open in Vivado: open the project, then Flow > Open Static Simulation > pick sim_1"
puts "Or use: gtkwave $vcd_dir/dvfs_sim.vcd"
puts "==========================================\n"

# Vivado build script: DVFS Controller
# Usage: vivado -mode batch -source build.tcl

set proj_dir [file dirname [info script]]
set proj_name "dvfs_controller"

create_project $proj_name $proj_dir/vivado_project -part xc7a35tcpg236-1 -force
set_property target_language Verilog [current_project]

add_files [glob $proj_dir/rtl/*.sv]
set_property top dvfs_top [current_fileset]

add_files -fileset sim_1 $proj_dir/tb/dvfs_tb.sv
set_property top dvfs_tb [get_fileset sim_1]

add_files -fileset constrs_1 $proj_dir/constraints/dvfs.xdc

reset_run synth_1
launch_runs synth_1 -jobs 4
wait_on_run synth_1

launch_runs impl_1 -to_step write_bitstream -jobs 4
wait_on_run impl_1

open_run impl_1
report_utilization -file $proj_dir/vivado_project/utilization.rpt
report_timing_summary -file $proj_dir/vivado_project/timing.rpt

puts "Build complete."

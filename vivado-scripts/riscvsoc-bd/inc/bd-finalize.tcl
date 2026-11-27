# ---- Validate, generate the HDL wrapper, add constraints, set the top ------------------------------
validate_bd_design
set WR_BUILD [llength [get_bd_ports -quiet wrRefClkP]]   ;# White Rabbit ports present? (query pre-close)
set RFB_BUILD [llength [get_bd_ports -quiet rfb_o]]      ;# RF-board GPIO ports present (RISCQ_RFB=1)?

make_wrapper -files [get_files $BD_NAME.bd] -top -import -force
generate_target all [get_files $BD_NAME.bd]
close_bd_design $BD_NAME

set_property top ${BD_NAME}_wrapper [current_fileset]

if {[file exists $SCRIPT_DIR/constraints-zcu216.xdc]} {
  add_files -fileset constrs_1 -norecurse $SCRIPT_DIR/constraints-zcu216.xdc
}
# RF-board builds (the BD grew rfb_* ports): the QICK RF board's DB_1V8_* pins
if {$RFB_BUILD && [file exists $SCRIPT_DIR/constraints-rfb.xdc]} {
  add_files -fileset constrs_1 -norecurse $SCRIPT_DIR/constraints-rfb.xdc
}
# White Rabbit builds (the BD grew wr* ports in bd-build.tcl): GTY placement + link clocks
if {$WR_BUILD && [file exists $SCRIPT_DIR/constraints-wr.xdc]} {
  add_files -fileset constrs_1 -norecurse $SCRIPT_DIR/constraints-wr.xdc
}
update_compile_order -fileset sources_1

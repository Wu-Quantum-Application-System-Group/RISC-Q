# QICK RF board (ZCU216 "RF board v2") control lines, from the QICK rfbv2 firmware's ios.xdc
# (qick_tprocv2_216_rfbv2_standard): the DB_1V8_* nets on the ADCIO / DACIO banks 84 / 87. Present
# only in RISCQ_RFB=1 builds (bd-build.tcl adds the rfb_gpio and its rfb_o / rfb_i ports).
# rfb_o bit:  0 PE_SI  1 PE_CLK  2 PE_LE  3 SDI  4 SER_CLK  5 SEL0  6 SEL1  7 SEL2  8 CSn
#             9 BRD_SEL_SEL0  10 BRD_SEL_SEL1  11 BRD_SEL_SEL2  12 BRD_SEL ;  rfb_i[0] = SDO
set_property -dict {PACKAGE_PIN AR12 IOSTANDARD LVCMOS18} [get_ports {rfb_o[0]}]   ;# DB_1V8_PE_SI
set_property -dict {PACKAGE_PIN AV10 IOSTANDARD LVCMOS18} [get_ports {rfb_o[1]}]   ;# DB_1V8_PE_CLK
set_property -dict {PACKAGE_PIN AT12 IOSTANDARD LVCMOS18} [get_ports {rfb_o[2]}]   ;# DB_1V8_PE_LE
set_property -dict {PACKAGE_PIN AP11 IOSTANDARD LVCMOS18} [get_ports {rfb_o[3]}]   ;# DB_1V8_SDI
set_property -dict {PACKAGE_PIN AP10 IOSTANDARD LVCMOS18} [get_ports {rfb_o[4]}]   ;# DB_1V8_SER_CLK
set_property -dict {PACKAGE_PIN B15  IOSTANDARD LVCMOS18} [get_ports {rfb_o[5]}]   ;# DB_1V8_SEL0
set_property -dict {PACKAGE_PIN B16  IOSTANDARD LVCMOS18} [get_ports {rfb_o[6]}]   ;# DB_1V8_SEL1
set_property -dict {PACKAGE_PIN C14  IOSTANDARD LVCMOS18} [get_ports {rfb_o[7]}]   ;# DB_1V8_SEL2
set_property -dict {PACKAGE_PIN AP12 IOSTANDARD LVCMOS18} [get_ports {rfb_o[8]}]   ;# DB_1V8_CSn
set_property -dict {PACKAGE_PIN AW9  IOSTANDARD LVCMOS18} [get_ports {rfb_o[9]}]   ;# DB_1V8_BRD_SEL_SEL0
set_property -dict {PACKAGE_PIN AV9  IOSTANDARD LVCMOS18} [get_ports {rfb_o[10]}]  ;# DB_1V8_BRD_SEL_SEL1
set_property -dict {PACKAGE_PIN AW11 IOSTANDARD LVCMOS18} [get_ports {rfb_o[11]}]  ;# DB_1V8_BRD_SEL_SEL2
set_property -dict {PACKAGE_PIN AU10 IOSTANDARD LVCMOS18} [get_ports {rfb_o[12]}]  ;# DB_1V8_BRD_SEL
set_property -dict {PACKAGE_PIN AR11 IOSTANDARD LVCMOS18} [get_ports {rfb_i[0]}]   ;# DB_1V8_SDO

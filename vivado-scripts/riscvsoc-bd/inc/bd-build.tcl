# ===========================================================================================
# Assemble the block design: ClockInterface + Zynq PS + user top IP + proc_sys_resets + RF Data
# Converter + AXI SmartConnect. Cell handles ($CLKIFC / $ZYNQ_PS / $TOP / $RFDC) are published at
# script scope for bd-finalize.tcl. Mirrors the RISC-Q utils/*.tcl, merged and proc-free.
# ===========================================================================================

create_bd_design -dir $BUILD_DIR/bd $BD_NAME

# ---- ClockInterface: three external LVDS clock pairs -> single-ended dspClk / hostClk / user_sysref ----
set CLKIFC [create_bd_cell -type module -reference ClockInterface clkifc]

create_bd_intf_port -mode Slave -vlnv xilinx.com:interface:diff_clock_rtl:1.0 dspClk
connect_bd_intf_net [get_bd_intf_ports dspClk] [get_bd_intf_pins $CLKIFC/dspClk_diff]
create_bd_intf_port -mode Slave -vlnv xilinx.com:interface:diff_clock_rtl:1.0 hostClk
connect_bd_intf_net [get_bd_intf_ports hostClk] [get_bd_intf_pins $CLKIFC/hostClk_diff]
create_bd_intf_port -mode Slave -vlnv xilinx.com:interface:diff_clock_rtl:1.0 user_sysref
connect_bd_intf_net [get_bd_intf_ports user_sysref] [get_bd_intf_pins $CLKIFC/user_sysref_diff]

set_property -dict [list CONFIG.FREQ_HZ $DSP_FREQ]  [get_bd_intf_ports dspClk]
set_property -dict [list CONFIG.FREQ_HZ $HOST_FREQ] [get_bd_intf_ports hostClk]
set_property -dict [list CONFIG.FREQ_HZ $DSP_FREQ]  [get_bd_pins $CLKIFC/dspClk]
set_property -dict [list CONFIG.FREQ_HZ $HOST_FREQ] [get_bd_pins $CLKIFC/hostClk]

# ---- Zynq UltraScale+ PS: supplies pl_clk0 / pl_resetn0 / M_AXI_HPM0_LPD ----
set ZYNQ_PS [create_bd_cell -type ip -vlnv xilinx.com:ip:zynq_ultra_ps_e:3.5 zynq_ps]
apply_bd_automation -rule xilinx.com:bd_rule:zynq_ultra_ps_e -config {apply_board_preset "1"} \
  [get_bd_cells zynq_ps]
connect_bd_net [get_bd_pins zynq_ps/pl_clk0] [get_bd_pins zynq_ps/maxihpm0_lpd_aclk]

# ---- User top IP ----
set TOP [create_bd_cell -type ip -vlnv user.org:user:${TOP_MODULE}:1.0 top]
connect_bd_net [get_bd_pins $CLKIFC/hostClk] [get_bd_pins $TOP/hostClk]
connect_bd_net [get_bd_pins $CLKIFC/dspClk]  [get_bd_pins $TOP/dspClk]

# ---- proc_sys_reset for each clock domain ----
set PS_RST  [create_bd_cell -type ip -vlnv xilinx.com:ip:proc_sys_reset:5.0 ps_rst]
set DSP_RST [create_bd_cell -type ip -vlnv xilinx.com:ip:proc_sys_reset:5.0 dsp_rst]
connect_bd_net [get_bd_pins zynq_ps/pl_resetn0] [get_bd_pins ps_rst/ext_reset_in] [get_bd_pins dsp_rst/ext_reset_in]
connect_bd_net [get_bd_pins dsp_rst/peripheral_reset] [get_bd_pins $TOP/dspRst]
connect_bd_net [get_bd_pins ps_rst/peripheral_reset]  [get_bd_pins $TOP/hostRst]
connect_bd_net [get_bd_pins $CLKIFC/hostClk] [get_bd_pins ps_rst/slowest_sync_clk]
connect_bd_net [get_bd_pins $CLKIFC/dspClk]  [get_bd_pins dsp_rst/slowest_sync_clk]

# ---- RF Data Converter (16 DAC + 16 ADC), config verbatim from the RISC-Q reference ----
set RFDC [create_bd_cell -type ip -vlnv xilinx.com:ip:usp_rf_data_converter:2.6 rf_data_converter]
set RFDC_TARGET [get_bd_cells rf_data_converter]
source $INC/rfdc-config.tcl
source $INC/rfdc-connect.tcl

# ---- AXI SmartConnect: PS HPM0_LPD -> { top S_AXIS, rfdc s_axi } ----
set AXI_CONNECT [create_bd_cell -type ip -vlnv xilinx.com:ip:smartconnect:1.0 smartconnect]
set_property CONFIG.NUM_SI 1 $AXI_CONNECT
set_property CONFIG.NUM_MI 2 $AXI_CONNECT
set_property CONFIG.NUM_CLKS {2} $AXI_CONNECT
set_property CONFIG.HAS_ARESETN {0} $AXI_CONNECT

connect_bd_intf_net [get_bd_intf_pins $AXI_CONNECT/M00_AXI]      [get_bd_intf_pins $TOP/S_AXIS]
connect_bd_intf_net [get_bd_intf_pins $AXI_CONNECT/M01_AXI]      [get_bd_intf_pins rf_data_converter/s_axi]
connect_bd_intf_net [get_bd_intf_pins zynq_ps/M_AXI_HPM0_LPD]    [get_bd_intf_pins $AXI_CONNECT/S00_AXI]
connect_bd_net      [get_bd_pins zynq_ps/pl_clk0]                [get_bd_pins $AXI_CONNECT/aclk]
connect_bd_net      [get_bd_pins $CLKIFC/hostClk]                [get_bd_pins $AXI_CONNECT/aclk1]

# ---- QICK RF-board control lines (RISCQ_RFB=1 builds): one dual-channel AXI GPIO on the PS clock,
# 13 outputs (the DB_1V8_* SPI / latch / board-select lines, placed by constraints-rfb.xdc) + 1 input
# (SDO). The board driver bit-bangs the attenuator, filter and expander protocols over it
# (riscq/board/rfboard.py); default output 0x1E0 = the four filter-bus selects idle high. ----
if {[info exists ::env(RISCQ_RFB)] && $::env(RISCQ_RFB) eq "1"} {
  set RFB [create_bd_cell -type ip -vlnv xilinx.com:ip:axi_gpio:2.0 rfb_gpio]
  set_property -dict [list CONFIG.C_GPIO_WIDTH {13} CONFIG.C_ALL_OUTPUTS {1} CONFIG.C_DOUT_DEFAULT {0x000001E0} \
                           CONFIG.C_IS_DUAL {1} CONFIG.C_GPIO2_WIDTH {1} CONFIG.C_ALL_INPUTS_2 {1}] $RFB
  set_property CONFIG.NUM_MI 3 $AXI_CONNECT
  connect_bd_intf_net [get_bd_intf_pins $AXI_CONNECT/M02_AXI] [get_bd_intf_pins $RFB/S_AXI]
  connect_bd_net [get_bd_pins zynq_ps/pl_clk0]    [get_bd_pins $RFB/s_axi_aclk]
  connect_bd_net [get_bd_pins zynq_ps/pl_resetn0] [get_bd_pins $RFB/s_axi_aresetn]
  create_bd_port -dir O -from 12 -to 0 rfb_o
  create_bd_port -dir I -from 0 -to 0 rfb_i
  connect_bd_net [get_bd_ports rfb_o] [get_bd_pins $RFB/gpio_io_o]
  connect_bd_net [get_bd_ports rfb_i] [get_bd_pins $RFB/gpio2_io_i]
}

assign_bd_address -offset 0x80000000 -range 0x10000000 \
  -target_address_space [get_bd_addr_spaces zynq_ps/Data] [get_bd_addr_segs $TOP/S_AXIS/reg0] -force
assign_bd_address

# ---- Host window: per-core results -> PS DDR4 over S_AXI_HP0_FPD (docs/soc/HostWindow.md) ----
# HP0 owns a DDRC port of its own (HP1/HP2 share one); the width is pinned to 32 so IP Integrator
# inserts no width converter, and the port is a DIRECT connection, not through the SmartConnect.
set_property -dict [list CONFIG.PSU__USE__S_AXI_GP2 {1} CONFIG.PSU__SAXIGP2__DATA_WIDTH {32}] $ZYNQ_PS
connect_bd_intf_net [get_bd_intf_pins $TOP/M_AXI_HOST] [get_bd_intf_pins zynq_ps/S_AXI_HP0_FPD]
connect_bd_net      [get_bd_pins $CLKIFC/hostClk]      [get_bd_pins zynq_ps/saxihp0_fpd_aclk]
assign_bd_address -target_address_space [get_bd_addr_spaces $TOP/M_AXI_HOST] \
  [get_bd_addr_segs zynq_ps/SAXIGP2/HP0_DDR_LOW] -force
assign_bd_address -target_address_space [get_bd_addr_spaces $TOP/M_AXI_HOST] \
  [get_bd_addr_segs zynq_ps/SAXIGP2/HP0_DDR_HIGH] -force

# ---- White Rabbit GTY pins (with_white_rabbit builds only — the IP then has wr* pins): the GT
# refclk + serial lanes go straight out as BD ports; constraints-wr.xdc places them (SFP0/X0Y4).
# wrMarker (the digital marker pin) stays unconnected — the marker rides a spare DAC instead. ----
if {[llength [get_bd_pins -quiet $TOP/wrRefClkP]]} {
  foreach p {wrRefClkP wrRefClkN wrRxP wrRxN} {
    create_bd_port -dir I $p
    connect_bd_net [get_bd_ports $p] [get_bd_pins $TOP/$p]
  }
  foreach p {wrTxP wrTxN} {
    create_bd_port -dir O $p
    connect_bd_net [get_bd_ports $p] [get_bd_pins $TOP/$p]
  }
}

# `riscvsoc-bd/` — block-design implementation of the floorplan

This is the **block-design counterpart** of the out-of-context bench in [`../riscvsoc`](../riscvsoc).
Same SoC (`PulseTableSoc`, 14 cores), same **floorplan** (cores → X0 Y3–Y7 bands 3/row, datapath →
`X1Y0:X5Y7`), same recipe (per-core `KEEP_HIERARCHY`, retiming, `df`+`1h`, `place ExtraNetDelay_high` /
`route AggressiveExplore`) — but built in a **real device context**: `PulseTableSoc` packaged as a user
IP in a Vivado block design alongside the **Zynq UltraScale+ PS + RF Data Converter + AXI SmartConnect**,
with real **ClockInterface BUFG** clocking from the board LVDS clocks and the real host-released reset.

**Purpose — the board image, and its difference from the bench.** This flow builds the programmable
ZCU216 image (`PulseTableSoc.bit` + `PulseTableSoc.xsa`). The OOC bench (`../riscvsoc`) reports `dspClk` WNS ≈ **−0.156 ns**
for the SoC *in isolation* with synthetic port clocks. This flow puts the identical SoC + floorplan into
the full ZCU216 image. The gap between the two WNS numbers is the **block-design / real-device penalty**:
the PS + RFDC sharing the die, BUFG clock insertion, the SmartConnect routing, and the fact that the SoC
synthesises **out-of-context as an IP child run** while place+route happen globally at the wrapper.

## How it differs from the OOC bench (what the comparison measures)

| | `../riscvsoc` (OOC) | `riscvsoc-bd` (this) |
|---|---|---|
| RTL | `GenPulseTableSocOoc` — `vivado=false`, plain `dspClk`/`clk` ports | `GenPulseTableSocJson <cfg> <dir> vivado` — `vivado=true`, `hostClk` + `X_INTERFACE`, `ClockInterface.v` |
| context | SoC alone, OOC | SoC IP + Zynq PS + RFDC + SmartConnect in a BD |
| clocks | `create_clock` on raw ports, async-grouped | board LVDS → `ClockInterface` BUFG → real clock tree |
| synth | one `synth_design -mode out_of_context -retiming` | BD wrapper `synth_1` + the SoC as an OOC IP child run (retiming pushed onto it via `RISCQ_IP_RETIMING`) |
| P&R | non-project `place_design`→`route_design` | project `impl_1` (`Performance_NetDelay_high` + post-route phys_opt) |
| floorplan | `../riscvsoc/pblocks-riscvsoc.tcl` (top-level names) | `pblocks-bd.tcl` (same floorplan, BD prefix `riscq_bd_i/top/inst/…` + PS/RFDC guard) |
| reset | synthetic | real host-released reset network |

Everything that *can* be held identical is — the divergences above are exactly the BD-context effects
being measured.

## Run

```bash
cd vivado-scripts/riscvsoc-bd
./build-riscvsoc-bd.sh                       # zcu216-14q.json, floorplan, synth + impl + bitstream + XSA
RISCQ_RUN_BITSTREAM=0 ./build-riscvsoc-bd.sh # stop after impl (no bitstream / XSA)
RISCQ_CONFIG=software/configs/x6y3.json ./build-riscvsoc-bd.sh   # a different SocSpec JSON (repo-relative)
./close-incremental.sh                       # then: the incremental TimingClosure pass on that build
```

Outputs land in `<repo>/build/riscvsoc-bd/` (git-ignored): the generated RTL, `timing_impl.rpt` /
`util_impl.rpt` (the headline WNS/TNS + per-pblock utilisation), `cones_impl.rpt` / `cones_paths.tsv`
(`../report-cones.tcl`), `PulseTableSoc.bit` + `PulseTableSoc.xsa` (unless `RISCQ_RUN_BITSTREAM=0`), the BD,
the `*.runs/` and `vivado.log`.
The driver echoes the impl WNS/TNS at the end. Compare that WNS to the `../riscvsoc` OOC number. Set
`RISCQ_PROJ_NAME=<name>` to build into `<repo>/build/<name>` instead (parallel designs).

### Results of record

The firmware of this tree needs a bitstream built from it: `play()` and `hold_puts_until` write
registers older RTL does not decode (an older bridge forwards the hold marker instead of holding).
The 8-core result is this tree's RTL; the 1- and 14-core results were built on an earlier tree (the
14-core one with 4-deep timed queues, before the configs moved to 32) and stand as those configs'
last timing — rebuild before loading them on a board.

**8 cores (`x6y3.json`, this tree):**
`RISCQ_CONFIG=software/configs/x6y3.json RISCQ_PROJ_NAME=x6y3 RISCQ_RUN_BITSTREAM=0 ./build-riscvsoc-bd.sh`
meets timing first pass, no incremental pass: dspClk **+0.008 ns**, 0 failing endpoints (WHS +0.004).
Margins this thin move by more than their size from one netlist to the next.
The 8 cores take the same X0 bands the 14q floorplan defines (`RISCQ_ROW`/`RISCQ_PERROW` defaults,
cores 0–7 → X0Y3 band 0 … X0Y5 band 1), so nothing but `RISCQ_CONFIG` changes — six fewer cores
competing for the column is the likely reason this closes where 14q needs `close-incremental.sh`.

**1 core on the slab fridge wiring (`victor-1q.json`):**
`RISCQ_CONFIG=software/configs/victor-1q.json RISCQ_PROJ_NAME=victor-1q ./build-riscvsoc-bd.sh` meets
timing first pass: dspClk **+0.083 ns** / 0 failing of 99 470 endpoints (WHS +0.010), `clk_pl_0` +2.743,
`hostClk` +5.829, all constraints met. ~17 min wall; LUT 6.7 %, FF 4.8 %, BRAM 3.7 %, URAM 1.3 %,
DSP 4.8 %. Gate on DAC 0, readout drive on DAC 3, demod on ADC 10, a 4096-row trace; the one core
takes X0Y3 band 0.

**14 cores (`zcu216-14q.json`):**
`build-riscvsoc-bd.sh` lands at dspClk **−0.015 ns** (86 failing endpoints, all core-internal and
pulse-buffer paths); `close-incremental.sh` — `inc/incr-close.tcl`, an incremental re-implementation
seeded by that run's own routed checkpoint with `read_checkpoint -incremental … -directive
TimingClosure` — closes it at **0.000 ns / 0 failing endpoints** (`clk_pl_0` +1.9, `hostClk` +2.1, the
async group +0.02), `routed_incr.dcp` being the closed design. Placer directives alone did not close it
(`Explore` −0.106, `AltSpreadLogic_high` −0.040, `ExtraTimingOpt` −0.123); an AggressiveExplore
phys_opt alone reproduced −0.015 exactly (the flow is deterministic).

## Files

This flow is **self-contained** — everything it needs lives in this directory (plus the shared
`../report-cones.tcl`):

| File | Role |
|---|---|
| `build-riscvsoc-bd.sh` | driver: generate BD RTL into the build dir, then launch Vivado on `flow-bd.tcl` with the floorplan + IP retiming |
| `flow-bd.tcl` | proc-free driver: sets config vars, then `source`s the `inc/*.tcl` steps |
| `inc/{config,create-project,package-ip,bd-build,bd-finalize,rfdc-config,rfdc-connect,run}.tcl` | the BD assembly: project, IP packaging, PS + RFDC + SmartConnect, synth + impl |
| `constraints-zcu216.xdc` | ZCU216 pin/clock constraints (added to the BD wrapper) |
| `constraints-wr.xdc` | White Rabbit GTY/SFP0 constraints, added only when the config sets `with_white_rabbit` |
| `constraints-rfb.xdc` | QICK RF-board (RF board v2) control-line pins, added only in `RISCQ_RFB=1` builds |
| `pblocks-bd.tcl` | the floorplan ported into the block-design hierarchy |
| `close-incremental.sh` + `inc/incr-close.tcl` | the optional incremental `TimingClosure` pass on a finished build (`timing_incr.rpt`, `routed_incr.dcp`) |

The driver selects the floorplan + core retiming through two `inc/run.tcl` hooks:

- **`RISCQ_PBLOCK_TCL`** — the pre-place floorplan file (→ `pblocks-bd.tcl`).
- **`RISCQ_IP_RETIMING`** — set `GLOBAL_RETIMING on` for the SoC's OOC IP synth run (the BD wrapper's
  `synth_1` never reaches the cores), so the cores are synthesised with retiming like the OOC bench.

## Env knobs

Handled by `build-riscvsoc-bd.sh`: `RISCQ_VIVADO_BIN`, `RISCQ_CONFIG` (`software/configs/zcu216-14q.json`),
`RISCQ_SKIP_GEN`, `RISCQ_PROJ_NAME` (`riscvsoc-bd`), `RISCQ_RUN_BITSTREAM` (`1` = bitstream + XSA; `0` =
impl only), `RISCQ_PLACE_DIRECTIVE` (`ExtraNetDelay_high`).

Read by `inc/bd-build.tcl`: `RISCQ_RFB` (`1` = add an AXI GPIO for the QICK RF board's attenuator /
filter / board-select lines, `rfb_o`/`rfb_i`, driven from the ARM by `software/riscq/board/rfboard.py`; default off).

Read by `inc/run.tcl`: `RISCQ_PHYSOPT_DIRECTIVE` (both phys_opt passes, e.g. `AggressiveExplore`),
`RISCQ_CSET_THRESH` (control-set threshold on the SoC's IP synth run; default off).

Read by `pblocks-bd.tcl`: `RISCQ_ROW` (3), `RISCQ_PERROW` (3), `RISCQ_CONFINE`
(`global`|`region`|`none`, default `global`), `RISCQ_BD_BASE` (`riscq_bd_i/top/inst`), `RISCQ_MREG_LOCK`
(`1` = `DONT_TOUCH` the carrierGen `ComplexMul` product DSPs so post-route phys_opt cannot strip their
MREG; default off).

> RTL-level levers (`replicateTime`, `df`, `1h`, `linkPipe`, the unconditional `KEEP_HIERARCHY` on each
> core) are baked into the BD RTL by `GenPulseTableSocJson` (the `PulseTableSoc` defaults = the floorplan
> stack), as in the OOC flow. The qubit count and DAC/ADC maps come from the JSON config it reads.

## Caveats

- This needs the full ZCU216 BD IP set (Zynq PS, RF Data Converter, SmartConnect) — it is a heavier,
  longer run than the OOC bench, and produces a real `impl_1`.
- The impl strategy is `Performance_NetDelay_high` + **post-route** phys_opt (`inc/run.tcl`'s), vs the OOC
  bench's `place → phys_opt → route → phys_opt`. Close, not byte-identical — noted because it is one of
  the BD-vs-OOC differences, not a controlled variable.

# RiscvSoc — the hard per-core unit (registered-boundary floorplan target)

**Source:** `src/riscq/soc/RiscvSoc.scala` · **Package:** `riscq.soc` · **Type:** `Component`

## Purpose

`RiscvSoc` is the **timing-critical core unit** carved out of
[`RiscqRfWithPulseTableFiber`](RiscqRfWithPulseTableFiber.md): a hard SpinalHDL `Component` (i.e. its
own Verilog module, hence a clean per-instance pblock target) holding the RISC-V core, its real BRAM/URAM
instruction+data RAM, the CPU-mapped control block, the posted-link bridge, and the core's event sinks —
**and nothing else**. Everything past the posted link (the converter-edge DSP datapath) stays *out*, in
the parent.

It exists so the floorplan can pin each core into its own clock-region pblock and have that placement
**transfer** between tops: `RiscvSoc` is byte-for-byte identical in the real [`PulseTableSoc`](PulseTableSoc.md)
and in the dummy floorplan harnesses ([floorplan-harnesses](floorplan-harnesses.md)). See
[ARCH](ARCH.md#the-two-region-floorplan) for the two-region floorplan this enables.

## Role in the system

```
        batch time                 posted writes
   time ─┐                              cmd : master Flow(Put) ─────────► DSP datapath (parent)
         │                              hostCmd : master Stream(HostCmd) ─► host window (parent)
         │                              done : out Bool ─────────────────► host DONE word (parent)
         ▼                                               ◄───────── resultIn : slave Flow(Put)
  ┌────────────────── RiscvSoc (hard Component, riscqCd) ──────────────────┐
  │  RiscqFiber(core) ── iBus/dBus ─► I/D RAM (Bram|Uram, 2 RW ports)       │
  │                        │                                                │
  │                        ├─► MemMapFiber: TimeMemMap + DoneMemMap + sinks │
  │                        ├─► PutBridge ─► cmd (out)                     │
  │                        └─► HostWindowBridge ─► hostCmd (out)             │
  │  sinks (one per reporting channel) ◄── resultIn (in)                    │
  └── iLoad (MasterBus slave-IO, dsp clock) ◄── host image load (parent CDC)┘
      dTap (MasterBus slave-IO, withTestTap only) ◄── sim RF writes
```

The far side of `cmd` / `resultIn` / `iLoad` is the **only** thing the dummy floorplan top and the real
`PulseTableSoc` differ on. [`RiscqFiber`](RiscqFiber.md) is the bottom of this stack;
[`RiscqRfWithPulseTableFiber`](RiscqRfWithPulseTableFiber.md) is the parent that wraps `RiscvSoc` and
attaches the DSP datapath across the link.

## Design rationale

- **Why a hard `Component`, not just a fiber.** `tilelink.fabric` cannot cross a hard Component
  boundary (it elaborates by walking nodes), so to get a clean per-core Verilog module the only crossings
  must be concrete `tilelink.Bus` / `Flow` IO. That is exactly why the boundary is the **posted link**:
  the link is already narrow, one-way and registered, so making it the module edge costs nothing. The
  host image-load and the sim test-tap, which *do* need to reach the internal fabric, enter as
  `MasterBus` slave-IO ports (see [SOC_TIPS](SOC_TIPS.md) §1).
- **Registered on both sides of the link ⇒ placement transfers.** The bridge inside `RiscvSoc` plus the
  parent's `keepPipe`/`linkPipe` stages mean swapping the dummy anchor for the real datapath cannot
  change a core's *internal* timing — so the fmax measured against a dummy in
  [floorplan-harnesses](floorplan-harnesses.md) is faithful to the real SoC.
- **No clock crossing inside the hard Component.** `RiscvSoc` elaborates in its parent's clock domain
  (the dsp/batch clock); that implicit domain clocks the RAM, the instruction arbiter and the `iLoad`
  slave-IO. `riscqCd` is the *same clock* but with the core reset, and wraps only the CPU + control
  fibers. The host→dsp CDC lives on the parent's fabric arc that drives `iLoad`, keeping it **out** of
  the per-core pblock.
- **Generous, fixed host-load / test-tap masters.** `RiscvSoc.defaultHostLoadM2s` (4-bit source, 32-bit
  address, 256-byte size) is a deliberate *superset* of every parent's host fabric; the parent's
  `iMemLoad` bridge resizes its narrower fields up into this fixed param so `RiscvSoc` stays identical
  across tops (the floorplan-transfer requirement).
- **BRAM vs URAM I/D RAM.** UltraRAM by default (`useUram`), block RAM otherwise. Their read latencies
  differ — block RAM with its output register is 2 cycles, the UltraRAM with `pipeNum = 1` is 3 — and
  the two RAM fibers are told the exact value (`memReadLatency`); a wrong one returns the previous
  read's word. A fetch therefore returns `memReadLatency + 2` cycles after its Get (the core-side
  pipe stage each way): 5 with the UltraRAM. The parent must build the core with `fetchLatency` at
  least that, or straight-line code runs below one instruction per cycle
  ([FetchPlugin](../riscv/FetchPlugin.md)); `PulseTableSoc` sets 5. `mem` carries `KEEP_HIERARCHY`
  so the floorplan can pin it.

## Interface & configuration

Key construction params (`case class RiscvSoc`):

- `plugins`, `riscqCd` — the core's plugin list and its (core-reset) clock domain.
- `memDepth` / `memWidth` / `memOutReg` / `useUram` — the I/D RAM shape and technology.
- `putAddrWidth` (28 = `SocSpecMap.putAddrWidth`) — width of the posted `Put` address, i.e. the size
  of the core's **put window** at `0x10000`: a store's address is `node · 0x10000 + offset`. Nodes
  `0..14` are this core's own channels (channel `k` = node `k`, one `0x10000` sub-window each —
  [`SocSpecMap`](SocSpec.md)), node `15` is the bridge's own in-stream wait marker
  ([PutBridge](PutBridge.md)); nodes `≥ 16` are system-wide units the parent routes to the board hub
  ([PutHub](PutHub.md)). `RiscvSoc` never needs its own
  system id — it only passes the address through. A `require` caps the width at **29 bits** so the
  window cannot reach the host window at `0x40000000`.
- `sinks` — the core-local inbox sinks, from the core's [`EventPlan`](EventLink.md)`.allSinks`. One
  `Area` is built per `SinkSpec`, by kind (`result` → `ReadoutResultSink`, `fifo` → `EventFifoSink`,
  `latest` → `LatestSink`, `mailbox` → `MailboxSink`), named `<name>Sink`; the channels' sinks sit at
  `0x4200 + 0x20·k` (`k` = the reporter's
  tag), the cross-core registers (`board`@`0x4300`, `release`@`0x4320`, `mbox0/1`@`0x4340/0x4360`,
  [PutHub](PutHub.md)) after them; each decodes its own window of `resultIn`. The default
  (`RiscvSoc.defaultSinks`) is the qubit build's readout-result sink plus the cross-core registers.
- `hostWinAddrWidth` (24) — width of the write-only [host window](HostWindow.md) at `0x4000_0000`
  (16 MB of PS DDR4 per core, for results).
- `readoutAccWidth` (32) — the readout accumulator width the `result` sink latches.
- `withTestTap` — add the sim-only `dTap` master into the data-bus decode so a testbench can schedule RF
  writes without a CPU program.

IO: `time` (in); `cmd` (master `Flow(Put)`); `hostCmd` (master `Stream(HostCmd)`);
`done` (out `Bool`, the run-completion level — [ControlMemMaps](ControlMemMaps.md));
`resultIn` (slave `Flow(Put(12))` — the up-link, puts into the inbox, [EventLink](EventLink.md)); `iLoad` and optional `dTap`
(`MasterBus` slave-IO). The CPU RAM base is `0x80000000`; the put window, host window, control block and
sink addresses are decoded off the data bus ([`PutBridge`](PutBridge.md) at `0x10000`,
[`HostWindowBridge`](HostWindow.md) at `0x4000_0000`, the control block at `0`, sink `k` at
`0x4200 + 0x20·k` — the qubit builds' demod sink giving `res`/`real`/`imag` at `0x4200/4/8`).

The core's posted stores leave pipelined inside one 1 GiB address window at a time
(`RiscqFiber(storeWindowBits = 30)`, see [PostedStoreShim](PostedStoreShim.md)): the RAM and the host
window each have a window to themselves, and the control block shares one with the put window. So a
burst of puts to any channels leaves one store per cycle and `wait_until`'s compare write rides along,
while a RAM store or a host-window store is issued only after every earlier ack — the RAM slave cannot
take a back-pressured response, and the `done` write must follow the last host-window store. A new
data-bus slave belongs in the shared window only if it answers through a `d` stage that takes
back-pressure and needs no store ordering against the others there.

The control block and the put bridge hang on the data-bus decoder with no pipe stage of their own —
each already answers through a registered `d` stage — so the only `StreamPipe.FULL` on their arc is
the core-side one in [`RiscqFiber`](RiscqFiber.md): a control-block read (`now()`, `read_res()`) takes
4 cycles and a store's ack returns 3 cycles after it is issued. The host window keeps a
`StreamPipe.FULL` each way of its own.

## Verification

`RiscvSoc` is exercised end-to-end as part of the SoC sims — the register-driven sign-off
[`PulseTableSocSim`](PulseTableSoc.md) (drives `dTap`) and the CPU-in-the-loop
[`PulseTableSocCpuSim`](PulseTableSoc.md). Its constituents are unit-checked on their own:
[`PutBridge`](PutBridge.md), [`EventLink`](EventLink.md) (`ReadoutResultLinkSim` / `EventSinkSim`),
[`HostWindowFunnelSim` / `HostWindowCpuSim`](HostWindow.md), [`RamOnFabricSim`](RiscqFiber.md).

## Related

[RiscqRfWithPulseTableFiber](RiscqRfWithPulseTableFiber.md) · [PulseTableSoc](PulseTableSoc.md) ·
[RiscqFiber](RiscqFiber.md) · [PutBridge](PutBridge.md) · [EventLink](EventLink.md) ·
[HostWindow](HostWindow.md) ·
[ControlMemMaps](ControlMemMaps.md) · [floorplan-harnesses](floorplan-harnesses.md) · [ARCH](ARCH.md) ·
[SOC_TIPS](SOC_TIPS.md)

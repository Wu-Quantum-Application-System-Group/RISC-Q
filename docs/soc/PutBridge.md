# PutBridge — core-side posted-write funnel for the put link

**Source:** `src/riscq/soc/link/PutBridge.scala` · **Package:** `riscq.soc.link` · **Type:** `Area` (Fiber-elaborated TileLink slave)

The bridge that lets a RISC-V core talk to converter-edge DSP that sits **physically far away**. It is a
tiny TileLink slave mapped over the core's whole put window; every CPU store into that window is **acked
locally in one cycle** and forwarded as one beat of a narrow, ordered, posted `Flow(Put)` that travels
down the long link with no return path. It is the head of the down-link; [PutLink](PutLink.md) pipes and
demuxes the stream, [PulseParamBuffer](PulseParamBuffer.md) consumes it at the far end.

## Role in the system

```
  CPU dBus ──Put──▶ PutBridge ──AccessAck (1 cyc, local)──▶ CPU       (core region)
                         │
                         └── Flow(Put){address,data} ─── linkPipe RegNext × N ──▶ demux ──▶ buffers
                                            posted, one-way, no back-pressure       (DSP region)
```

It lives next to the core (inside `RiscvSoc`; see [RiscqRfWithPulseTableFiber](RiscqRfWithPulseTableFiber.md)),
which re-exports the bridge's `cmd` stream so the parent can apply the `linkPipe` stages and route it.
The window is the core's **put window** (`putAddrWidth = 28`): `node · 0x10000 + offset`, where nodes
`0..14` are the core's own channels (gate drive / readout drive / demod on the qubit builds) and nodes
`≥ 16` are system units the parent hands to the board hub ([PutLink.nonLocal](PutLink.md)). The bridge
interprets one node, its own: node `15` (`SocSpecMap.waitNode`) is the in-stream wait below. Every other
word store is acked and forwarded the same way.

## Why a local ack is correct — the lead-time contract

The core's `LsuPlugin` issues a TileLink write and **waits for a d-channel `AccessAck`**. You cannot
simply drop the D channel and stretch the bus across the die: the CPU would hang, and adding pipeline
stages to a *round-trip* bus only lengthens the stall. The fix is to **terminate D locally** — the bridge
acks in one cycle so the store retires next cycle and the core's bus arc stays short and inside the core
region — while the actual write travels **posted** (no ack) down the long haul.

This is sound only because the CPU is a **lead-time scheduler, not a real-time driver**: it writes a pulse
table entry and a `startTime = time + lead`, and the DSP's `TimedQueue` emits the pulse at the exact cycle
`time == startTime`. The *arrival time of the posted write is irrelevant* as long as it lands before `time`
reaches `startTime` (i.e. `lead > link latency`). So the long posted path costs only a constant,
predictable latency the lead time absorbs — nothing on it is timing-critical. See [ARCH](ARCH.md) ("The
key enabler") for the full rationale, and [PulseGenerator](../dsp/PulseGenerator.md) / [TimedQueue](../dsp/TimedQueue.md)
for the lead-time pop. Alternatives rejected: making stores posted *inside* `LsuPlugin` (touches the
verified core) and a wide async TileLink CDC FIFO (carries the full a+d channel set, harder to span than a
one-way register chain).

## Behaviour & contracts

- **Write-only.** `up.m2s.supported` advertises only single-word (size-4) `PutFull`/`PutPartial` and
  `s2m.none()`, so the fabric **never routes a Get/read here**. Channel reports return on the separate up-`Flow`
  ([EventLink](EventLink.md)); control-block reads are core-local ([ControlMemMaps](ControlMemMaps.md)).
- **One ordered posted beat per accepted TileLink Put.** `cmd.valid := bus.a.fire && !isWait`, with `address` rebased to the
  put window and the 32-bit `data` passed through. A single path is a shift register, so **order is
  preserved** — all the per-generator write sequencing needs (write `startTime`, then the table entry,
  then the `outId` fire, all in order to the same buffer, so the fire enqueues the just-written `startTime`).
- **No back-pressure on the link.** A `Flow` has none; a beat that left the bridge is never dropped on
  the way. Cross-generator order is *not* guaranteed and does not need to be — the fire selects by
  `startTime` value, not arrival.

## In-stream wait

A store to node `waitNode` is a **marker**, not a write. The bridge takes it, sends nothing down the
link, and holds every put behind it until the core's `time` has reached the marker's data word:

```
hold_puts_until(t - RQ_HOLD_LEAD);   // riscq.h: one store to RQ_PUT_WAIT
play(ch, slot, t);                   // leaves the bridge when time reaches t - RQ_HOLD_LEAD
```

**Why it exists.** A channel's `TimedQueue`s hold `queue_depth` entries and drop a push when full, so
software paces a long gate train: a runtime loop pushes gate `k` when gate `k−4` starts
(`riscq.cal.base.TRAIN_AHEAD`). Done with `wait_until`, that pacing stops the whole CPU on a store and
a halting read — 14 of the 20 cycles a train gate cost. The marker delays the *puts* instead, where
they already queue, and costs one store: a train gate in a loop costs 10.5 cycles instead of 22.4.

**How it holds.** While a marker's time is ahead, the bridge takes no `a` beat and returns no ack. The
stores behind it wait in the bus pipes and in the [`PostedStoreShim`](PostedStoreShim.md)'s buffer —
about eight in all — and the CPU stalls on its next store only when those are full. Nothing else in the
core is stopped.

**Timing.** The compare is registered, like `TimeMemMap.waitTimeCmp`: `late = RegNext((deadline − time) > 0)`
as a signed distance, so it is correct across the `time` counter's 2^32 wrap for any deadline within
±2^31. A marker taken at cycle `c` loads the deadline; the compare sees it at `c+2`, and a `fresh` flag
holds the stream at `c+1`. So a put behind a marker leaves one cycle after the deadline, and a marker
whose time has passed costs the stream one idle cycle. Out of reset nothing is held, whatever `time`
reads.

**What waits for a held put.**
- Every later put, of any channel and to any system node: the stream is one ordered path.
- A halting read, a RAM store and a host-window store: the shim issues those only after every earlier
  store's ack, so `hold_puts_until(t); play(…); now()` returns after `t`. The firmware's exit sequence
  stores its status word to RAM before it raises `done`, so `done` follows the last held put too.
- **Not** a control-block store (`timeCmp`): it shares the puts' store window and may reach its
  register while puts are held. Nothing reads that order.

**The lead.** A held put skips the CPU's time read and the bus round trip, so it needs less lead than
`LEAD`: the minimum working lead of `hold_puts_until(t − l); play(ch, s, t)` is 45 batches at
`link_pipe = 4` (35 for the phase path, 10 from the bridge to the queues), against 57 for
`t = now() + l; play(…)` on the same two-pulse scan. `riscq.map.HOLD_LEAD = 60` is the software
constant.

## Latency

Ack is 1 cycle (`bus.d << rsp.stage()`). The posted path adds `linkPipe` plain `RegNext` stages each way
(default 4), all timing-insensitive — see [PutLink](PutLink.md).

## Configuration

`PutBridge(putAddrWidth, waitNode)` — the byte-address width of the put window (and of the `Put.address`
field), `SocSpecMap.putAddrWidth` in every build, and the node whose stores are wait markers,
`SocSpecMap.waitNode` (the last local node, so a core has at most 15 channels). `time` is driven by the
parent with the core's copy of the batch time. The data width is fixed at 32.

## Verification

`riscq.soc.sim.PutBridgeSim` drives the bridge's TileLink slave with a `MasterAgent` issuing an
interleaved stream of word stores across two sub-windows plus one system put (node `0x21`) and asserts:
every accepted TileLink `Put` emerges as exactly one `Flow(Put)` beat **in order** with the right
`{address, data}`; the system put leaves on `PutLink.nonLocal` untouched and on no channel; the demux routes each beat to
the correct rebased sub-window; and **every store completes** (`putFullData` blocks on the D ack, so a
missing ack would hang — proving the local ack keeps up at one store per request). `time` runs from
the upper half of its range, so a bridge that held on an unarmed deadline would hang that phase. For the
in-stream wait it then checks that a marker never reaches the link, that the put behind a marker leaves
no earlier than the deadline and at most 4 cycles after it (measured: 1) — for a deadline ahead, a
deadline across the 2^32 wrap, and two markers in a row — and that a marker already due stalls nothing.

`software/tests/test_pulse.py::test_held_train_plays_back_to_back` (co-sim) is the end-to-end check: 24 gates of
18 batches on an 18-batch grid, each with its own phase offset, play their exact golden DAC windows
when paced by the hold, and do not when paced by `wait_until`.

```bash
mill runMain riscq.soc.sim.PutBridgeSim
```

## Related

- [PutLink](PutLink.md) — the `Put` bundle, the `linkPipe` pipe, and the address demux.
- [PulseParamBuffer](PulseParamBuffer.md) — the far-end consumer of the demuxed stream.
- [EventLink](EventLink.md) — the up-`Flow` that carries the channels' reports back.
- [ARCH](ARCH.md) — the posted-link architecture and the lead-time enabler.
- [RiscqRfWithPulseTableFiber](RiscqRfWithPulseTableFiber.md) — the qubit core that instantiates it.

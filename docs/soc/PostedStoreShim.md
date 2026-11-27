# PostedStoreShim — local-ack posted-store adapter

**Source:** `src/riscq/soc/fabric/PostedStoreShim.scala` · **Package:** `riscq.soc.fabric` · **Type:** `Component`

## Purpose

Makes CPU stores effectively non-blocking. It sits on the core's simplified
[`DataMemBus`](../riscv/LsuPlugin.md) and **acks a write locally in one cycle** so the store retires
immediately, while the write drains downstream in the background — **pipelined**, one store per cycle,
without waiting for the ack of the store before it. Reads pass through and return the slave's real
response. The [LsuPlugin](../riscv/LsuPlugin.md) keeps its plain single-outstanding contract (send
`cmd`, wait for `rsp` — or, built with `storeNoRsp`, take a store as done when its `cmd` is accepted).

## Role in the system

Spliced inside [`RiscqFiber`](RiscqFiber.md), between the LSU and the `DataMemBusToTilelink` bridge:

```
LsuPlugin.dBus ──► PostedStoreShim ──► DataMemBusToTilelink ──► dBus (Tilelink fabric master)
                   (write: ack here, 1 cyc; leaves pipelined)
                   (read : forward alone, real rsp)
```

It is the **local-store** half of the SoC's posting strategy; the [`PutBridge`](PutBridge.md)
is the same idea applied to channel writes over the long posted link (see [ARCH](ARCH.md), "What crosses
the gap"). Both exist
because the LSU waits for a d-channel ack — posting the ack near the core keeps that arc short and
fast.

## Design rationale

- **Why post stores at all.** The LSU issues one access and *halts* until its `rsp`. If every store
  waited for the slave's round-trip ack, store-heavy code would stall on the bus latency. Acking writes
  locally lets the CPU commit the store next cycle.
- **Store buffer preserves program order.** An accepted write is dropped into a small `StreamFifo`
  (`bufDepth` entries) and drained downstream in order. A read is **held until the shim owes no
  store** — none buffered, none in flight — so it can never overtake a not-yet-written store:
  store→load RAW stays correct (the read is only forwarded after the slave committed every prior
  write). `owed` counts stores from the cycle they are accepted to their ack. It is a counter of its
  own because the buffer shows a store at its output one cycle after taking it and `pending` counts
  only stores in flight: neither sees a store accepted on the previous cycle, and a `storeNoRsp`
  master can present a load of that word right then (the blocking LSU never could — its next access
  came two cycles later). Without the counter `rv32ui-p-{sb,sh,sw}` fail under RVLS.
- **Stores are pipelined; only a read needs the bus to itself.**
  A store's ack carries no information, so the next buffered store goes out the cycle after the one
  before it instead of a bus round trip (4 cycles or more in the SoC) later. `pending` counts the acks still
  to come and `readInflight` marks the one read: with a read in flight the next `down.rsp` is the
  read's and is forwarded to `up.rsp`, otherwise it is a store ack and is swallowed. A read is issued
  only at `pending = 0`, so the two never mix. The zero/full tests of `pending` are registers updated
  with the count, which keeps the issue path one flop deep.
- **One address window in flight at a time.** Stores in flight together all target the same
  `2^windowBits`-byte window; a store to another window waits for `pending = 0`. The window of each
  store is compared with the previous one's when it is buffered, so the issue path sees one flag.
  With one slave per window (the default 64 KiB windows keep any 64 KiB-aligned slaves apart) a slave
  takes its stores in order and acks them in order on one path: two slaves never answer in the same
  cycle, and store→store order across slaves is what a one-at-a-time bus gave. This rule exists
  because the fabric's `d` channel is one arbiter: the CPU RAM slave
  ([`TileLinkCpuMemFiber`](TileLinkMemFiber.md)) has no buffer for a back-pressured response, so an
  ack of its own that met another slave's would be lost and `pending` would never return to zero.
  [`RiscvSoc`](RiscvSoc.md) widens the window to 1 GiB, which gives the RAM and the host window a
  window each and lets the control block and the put window share one — both of those answer through
  a registered `d` stage that takes back-pressure, and no program reads the order of a control write
  against a put.
- **At most `bufDepth` stores in flight.** The [`HostWindowBridge`](HostWindow.md) withholds its ack
  while the far side stalls, so `pending` can sit non-zero; at the bound issuing pauses. The same
  number sizes the Tilelink source ids `DataMemBusToTilelink` hands out in rotation, one per in-flight
  request.
- **`up.rsp` stays a backpressure-free `Flow` — no arbiter.** Because the upstream master is blocking
  single-outstanding, the synthetic write-ack (a `RegNext` of an accepted write) and a forwarded read
  response are **never live in the same cycle** (the master is idle of writes whenever a read is in
  flight), so they combine with a plain OR — no arbitration needed.
- **Two masters.** For the blocking LSU the shim answers a store with a local ack one cycle after
  buffering it (`ackStores = true`). An LSU built with `RiscqParam.storeNoRsp` takes `up.cmd.ready`
  as the store's completion and must see read responses only, so the shim is built with
  `ackStores = false` and `up.rsp` is the read response alone ([LsuPlugin](../riscv/LsuPlugin.md)).
  [`RiscqFiber`](RiscqFiber.md) picks the mode from the core's flag.
- **Must be pinned to the core's reset.** The shim is stateful; [`RiscqFiber`](RiscqFiber.md) wraps it
  in the captured core clock domain so the host reset clears its buffer. Without that it powers up with
  a garbage FIFO and drains a stray store on release.

## Latency / timing

- **Write:** `up.cmd` accepted this cycle, `up.rsp` (the local ack) next cycle, mirroring the slave's
  single-cycle response latency — two CPU cycles per store with the blocking LSU. With
  `ackStores = false` the store is over when it is accepted: one cycle.
- **Read:** the downstream slave's real latency, plus any wait for the store buffer to drain and the
  last store ack to return first.
- The CPU only back-pressures when the buffer is full (`bufDepth` posted stores waiting).
- **Measured in co-sim** (`sim-2q`, a `storeNoRsp` core; cycles between two `now()` reads, which are 4
  apart with nothing between them): 4 / 8 / 16 puts cost 13 / 17 / 25 — one cycle a store, plus the 5
  the closing read waits for the last store to reach the bus and be acked. A put's or a control-block
  store's ack returns 3 cycles after the store is issued, so no more than three are in flight and the
  `bufDepth` bound is not reached. With one more pipe stage each way in front of the slave the ack
  would return after 5, and a burst would run one cycle a store until `bufDepth` were in flight, then
  at four stores per 6 cycles — which is why those slaves have no pipe stage of their own
  ([SOC_TIPS](SOC_TIPS.md) §12.5).

## Contract & caveats

- **Preserved:** same-slave store ordering, store→load RAW (the read waits for an empty buffer and
  every ack), and store→store ordering between address windows (a store to another window is issued
  only after every earlier ack).
- **Relaxed:** the CPU proceeds before a write lands (the early ack), and stores to *different slaves
  inside one window* may land a cycle apart in either order. In `RiscvSoc` that pair is the control
  block and the put window.
- **A window boundary must not fall inside a slave that cannot take `d` back-pressure together with
  another slave** — i.e. give the RAM its own window. This is a property of the SoC's address map; the
  shim cannot check it.

## Interface & configuration

- `p : DataMemBusParam` — the bus geometry (matches the LSU's `dBus`).
- `bufDepth` (default 4) — store-buffer depth (posted stores waiting before the CPU back-pressures)
  and the bound on stores in flight downstream.
- `windowBits` (default 16) — stores to one `2^windowBits`-byte window may be in flight together.
- `ackStores` (default true) — answer a store with a local ack on `up.rsp`; false for a `storeNoRsp` core.
- `io.up` (slave `DataMemBus`) ← LSU; `io.down` (master `DataMemBus`) → the Tilelink bridge.

Standalone `Component` so it can be unit-tested in isolation.

## Verification

[PostedStoreShimSim](../../src/riscq/soc/sim/PostedStoreShimSim.scala) drives `io.up` as each LSU
would — the blocking one, which waits for every store's ack, then the `storeNoRsp` one, which issues
its next access the cycle after a store is taken and fails the sim on any response it is not waiting
for — and models `io.down` as a byte-masked golden memory over two address windows that answers in
order. It fires 3000 random reads/writes over a small
(8 words per window) address set — so store→load RAW collisions are frequent — in each of three
phases: randomised back-pressure with a 1–3 cycle response, an always-ready 6-cycle response (a bus
round trip long enough to fill the in-flight bound), and the same with every 25th store ack withheld
for 60 cycles. Every read is
checked against an architectural reference updated at issue time, and the down model checks the
pipelining contract on every accepted command: stores in program order, a read only with nothing in
flight, a store only with fewer than `bufDepth` stores in flight and all of them in its own window. A
final read-sweep proves every posted store drained correctly. This proves the CPU never deadlocks,
reads return correct data, RAW is honoured, stores really are pipelined (the in-flight count reaches
the bound) but only inside one window, and a stalled ack pauses issuing. Removing either the window
term or the read's `pending = 0` term from the shim fails the sim. The splice is additionally covered
under RVLS by [RamOnFabricSim](RiscqFiber.md), and with the 1 GiB window by the CPU-in-the-loop SoC
sims (`PulseTableSocCpuSim`, `HostWindowCpuSim`, `XcoreCpuSim`).

```bash
mill runMain riscq.soc.sim.PostedStoreShimSim
```

## Related

[RiscqFiber](RiscqFiber.md) · [LsuPlugin](../riscv/LsuPlugin.md) · [PutBridge](PutBridge.md) ·
[ARCH](ARCH.md)

package riscq.soc.fabric

import spinal.core._
import spinal.lib._
import riscq.riscv.misc.{DataMemBus, DataMemBusParam, DataMemCmd}

/**
 * Data-bus **posted-store adapter** on the core's simplified [[DataMemBus]] — spliced between the
 * [[riscq.riscv.execute.LsuPlugin]] and the `DataMemBusToTilelink` bridge inside [[RiscqFiber]]. It
 * leaves the verified LSU untouched — the core keeps its plain blocking, single-outstanding contract
 * (send `cmd`, wait for `rsp`) — but satisfies a **store** locally so it retires fast, making writes
 * effectively non-blocking:
 *
 *  - A read (`cmd.write = False`) is forwarded transparently and returns the slave's real `rsp`.
 *  - A write is dropped into a small store buffer and **acked locally in one cycle**, so the CPU store
 *    commits next cycle while the write drains downstream in the background.
 *
 * Downstream, **stores are pipelined; only a read needs the bus to itself**.
 * A buffered store goes out without waiting for the ack of the one before it, so a burst
 * leaves one store per cycle instead of one per bus round trip. Two rules bound that:
 *
 *  - **One address window at a time.** Stores in flight together all target the same
 *    `2^windowBits`-byte address window; a store to another window waits until every ack has
 *    returned. With one slave per window, that slave takes its stores in order and acks them in
 *    order on one path, so two slaves never answer in the same cycle and store→store order across
 *    slaves is exactly what a one-at-a-time bus gave. The SoC chooses the windows: slaves it puts in
 *    one window must take back-pressure on their acks and need no store order between each other
 *    (see `RiscvSoc`); the RAM slave has no buffer for a back-pressured ack, so it has a window to
 *    itself.
 *  - **At most `bufDepth` stores in flight.** A slave may withhold an ack (the host window stalls on
 *    a full FIFO); issuing then pauses instead of overflowing the count.
 *
 * A read is held until the buffer is empty **and** every store ack has returned, so it can never
 * overtake a not-yet-written store (store→load RAW stays correct) and its response is unambiguous:
 * with a read in flight the next `rsp` is the read's, otherwise it is a store ack and is swallowed.
 *
 * Because the upstream master is **blocking single-outstanding** (the LSU issues one access and halts
 * until its `rsp`), the local write-ack and a forwarded read response are never live in the same cycle
 * — the master is idle of writes whenever a read is in flight — so `up.rsp` stays a backpressure-free
 * [[Flow]] (no arbiter needed).
 *
 * Standalone `Component` so it can be unit-tested in isolation (drive `io.up`, model `io.down` with a
 * golden memory — see `PostedStoreShimSim`).
 *
 * @param bufDepth   store-buffer depth — the number of posted stores waiting before the CPU
 *                   back-pressures — and also the bound on stores in flight downstream.
 * @param windowBits stores to the same `2^windowBits`-byte window may be in flight together. The
 *                   default keeps any slaves mapped on 64 KiB boundaries apart.
 * @param ackStores  answer a store with a local ack on `up.rsp` (the blocking LSU). False for an LSU
 *                   built with `storeNoRsp`, which takes `up.cmd.ready` as the store's completion.
 */
case class PostedStoreShim(p: DataMemBusParam, bufDepth: Int = 4, windowBits: Int = 16,
                           ackStores: Boolean = true) extends Component {
  val io = new Bundle {
    val up   = slave(DataMemBus(p))
    val down = master(DataMemBus(p))
  }

  val isWrite = io.up.cmd.write

  // ── store buffer: the full cmd of each accepted write, drained downstream in order. `sameWindow`
  //    says the store targets the window of the store buffered just before it; comparing at push
  //    keeps the comparator off the issue path, which then sees one flag. ──
  case class Entry() extends Bundle {
    val cmd        = DataMemCmd(p)
    val sameWindow = Bool()
  }
  val sbuf = StreamFifo(Entry(), bufDepth, forFMax = true)

  def window(address: UInt): UInt = address(p.addressWidth - 1 downto windowBits)
  // No reset: the first store finds nothing in flight, so it goes out whatever its flag says.
  val lastWindow = Reg(UInt(p.addressWidth - windowBits bits))
  when(sbuf.io.push.fire) { lastWindow := window(io.up.cmd.address) }

  sbuf.io.push.valid              := io.up.cmd.valid && isWrite
  sbuf.io.push.payload.cmd        := io.up.cmd.payload
  sbuf.io.push.payload.sameWindow := window(io.up.cmd.address) === lastWindow

  // ── what is in flight downstream: `pending` store acks still to come, or one read. The zero/full
  //    tests are registered alongside the count, so the issue path stays one FF deep. ──
  val pending      = Reg(UInt(log2Up(bufDepth + 1) bits)) init 0
  val pendingZero  = RegInit(True)
  val pendingFull  = RegInit(False)
  val readInflight = RegInit(False)

  // Stores the shim still owes the slaves: buffered or in flight. The buffer shows a store at its
  // output one cycle after taking it and `pending` counts only the stores in flight, so neither sees a
  // store taken on the previous cycle — and a master that completes a store on `cmd.fire`
  // (`storeNoRsp`) can present a read of that very word on the next one. A read waits for zero.
  val owed     = Reg(UInt(log2Up(2 * bufDepth + 1) bits)) init 0
  val owedZero = RegInit(True)

  val head       = sbuf.io.pop.payload
  val drainStore = sbuf.io.pop.valid                 // a buffered store is waiting to go out
  // Every store issued while another is in flight has its flag set, so everything in flight shares
  // the window of the store before the head — and `head.sameWindow` puts the head in it.
  val issueStore = drainStore && !readInflight && !pendingFull && (pendingZero || head.sameWindow)
  val readClear  = owedZero && !readInflight         // nothing owed: the bus is a read's alone
  val issueRead  = readClear && io.up.cmd.valid && !isWrite

  io.down.cmd.valid   := issueStore || issueRead
  io.down.cmd.payload := drainStore ? head.cmd | io.up.cmd.payload
  sbuf.io.pop.ready   := issueStore && io.down.cmd.ready

  val readRsp  = io.down.rsp.valid && readInflight
  val storeAck = io.down.rsp.valid && !readInflight
  val storeOut = sbuf.io.pop.fire

  when(issueRead && io.down.cmd.ready) { readInflight := True }
  when(readRsp)                        { readInflight := False }

  val pendingNext = CombInit(pending)
  when(storeOut && !storeAck) { pendingNext := pending + 1 }
  when(!storeOut && storeAck) { pendingNext := pending - 1 }
  val storeIn  = sbuf.io.push.fire
  val owedNext = CombInit(owed)
  when(storeIn && !storeAck) { owedNext := owed + 1 }
  when(!storeIn && storeAck) { owedNext := owed - 1 }
  owed     := owedNext
  owedZero := owedNext === 0

  pending     := pendingNext
  pendingZero := pendingNext === 0
  pendingFull := pendingNext === bufDepth

  // up.cmd.ready: a write fires when buffered; a read fires when forwarded downstream
  io.up.cmd.ready := isWrite ? sbuf.io.push.ready | (readClear && io.down.cmd.ready)

  // up.rsp: the synthetic write-ack (registered one cycle after accept, mirroring the slave's
  // single-cycle response latency) OR'd with the forwarded read response — mutually exclusive by the
  // blocking-master invariant above, so a plain OR is safe.
  // The local write ack, one cycle after the store is buffered — for a master that waits for it. A
  // master built with `storeNoRsp` completes a store on `cmd.fire` and must see read responses only.
  val writeAck = if (ackStores) RegNext(io.up.cmd.fire && isWrite) init (False) else False
  io.up.rsp.valid := writeAck || readRsp
  io.up.rsp.data  := io.down.rsp.data    // meaningful only for a read; a write ignores rsp.data
}

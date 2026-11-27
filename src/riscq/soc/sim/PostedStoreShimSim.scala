package riscq.soc.sim

import spinal.core._
import spinal.core.sim._
import spinal.lib.sim.{StreamMonitor, StreamReadyRandomizer}
import riscq.riscv.misc.DataMemBusParam
import riscq.soc.fabric.PostedStoreShim

import scala.collection.mutable
import scala.util.Random

/**
 * Unit sign-off for [[riscq.soc.fabric.PostedStoreShim]] (the posted-store adapter on the simplified
 * [[riscq.riscv.misc.DataMemBus]]).
 *
 * The testbench drives `io.up` exactly as the core's LSU would — strictly **single-outstanding** and
 * blocking (issue one `cmd`, wait for its `rsp`, then issue the next) — and models `io.down` as a
 * byte-masked golden memory spread over **two address windows** (two downstream slaves) that answers
 * in order. It fires a random read/write mix over a small address set (so store→load RAW collisions
 * are frequent) and checks every read against an architectural reference updated at issue time. A
 * final read-sweep proves every posted store eventually drained to memory correctly.
 *
 * The same mix runs in three phases, one per downstream behaviour:
 *
 *   - `random`  — randomised back-pressure (`down.cmd.ready`) and a 1–3 cycle response;
 *   - `bus`     — always ready, a fixed 6-cycle response, so a store burst fills the in-flight bound;
 *   - `stalled` — as `bus`, but every 25th store ack is withheld for 60 cycles (the host window on
 *                 a full FIFO).
 *
 * The down model checks the pipelining contract on every accepted command: stores arrive in program
 * order; a read is accepted only with nothing in flight; a store is accepted only with fewer than
 * `bufDepth` stores in flight, all of them in its own address window, and never behind a read.
 *
 * What this proves: writes are acked (the CPU never deadlocks), reads return correct data, store→load
 * RAW is honoured, stores really are pipelined (the in-flight count reaches `bufDepth`) but only
 * inside one window, and a stalled ack pauses issuing instead of losing a store.
 *
 *   mill runMain riscq.soc.sim.PostedStoreShimSim
 */
object PostedStoreShimSim extends App {
  val p          = DataMemBusParam(addressWidth = 32, dataWidth = 32)
  val bases      = Seq(0x80000000L, 0x00010000L)   // two address windows = two downstream slaves
  val NWORDS     = 8                               // per window; small ⇒ frequent same-address (RAW) collisions
  val bufDepth   = 4
  val windowBits = 16

  def address(w: Int): Long = bases(w / NWORDS) + 4L * (w % NWORDS)   // w = a word of the golden memory
  def window(w: Int): Int   = w / NWORDS
  def word(addr: Long): Int = {
    val b = bases.indexWhere(base => (addr >> windowBits) == (base >> windowBits))
    assert(b >= 0, s"address ${addr.toHexString} is outside both windows")
    b * NWORDS + ((addr - bases(b)) / 4).toInt
  }

  def applyMask(orig: Long, data: Long, mask: Int): Long = {
    var w = orig
    for (b <- 0 until 4 if ((mask >> b) & 1) == 1) {
      val byte = (data >> (b * 8)) & 0xFF
      w = (w & ~(0xFFL << (b * 8))) | (byte << (b * 8))
    }
    w & 0xFFFFFFFFL
  }

  // Both masters: the blocking LSU, which waits for the local ack of every store, and the `storeNoRsp`
  // LSU, which takes `cmd.ready` as a store's completion and so can issue its next access — a load of
  // the word just stored included — on the very next cycle.
  for (ackStores <- Seq(true, false))
  SimConfig.compile(PostedStoreShim(p, bufDepth, windowBits, ackStores)).doSim(s"rand_ack$ackStores", seed = 42) { dut =>
    val tag = if (ackStores) "acked stores" else "storeNoRsp"
    val cd = dut.clockDomain
    cd.forkStimulus(10)

    // init
    dut.io.up.cmd.valid   #= false
    dut.io.down.rsp.valid #= false
    cd.waitSampling()

    val mem = Array.fill(bases.size * NWORDS)(0L)   // the down slaves' memory
    val ref = Array.fill(bases.size * NWORDS)(0L)   // architectural reference (updated at issue, program order)

    // watchdog: a deadlock would otherwise hang forever
    fork { cd.waitSampling(2000000); simFailure("timeout / deadlock") }

    var cycle = 0L
    cd.onSamplings { cycle += 1 }

    // ── the phase's downstream behaviour ──
    var latency    = () => 1                       // cycles from accept to the response, at least 1
    var stallEvery = 0                             // withhold every n-th store ack (0 = never)
    val stallFor   = 60
    val ready      = StreamReadyRandomizer(dut.io.down.cmd, cd)

    // ── down slaves: one in-order response per accepted command; the contract is checked at accept ──
    case class Flight(isWrite: Boolean, w: Int, rdata: Long, dueAt: Long)
    val inflight     = mutable.Queue[Flight]()
    val issuedStores = mutable.Queue[(Int, Long, Int)]()   // (word, data, mask) in program order
    var lastDue      = 0L
    var storeCount   = 0
    var maxStores    = 0                                   // most stores in flight together
    var pipelined    = 0                                   // stores accepted behind an unacked store

    StreamMonitor(dut.io.down.cmd, cd) { c =>
      val w = word(c.address.toLong)
      if (c.write.toBoolean) {
        assert(issuedStores.dequeue() == ((w, c.data.toLong, c.mask.toInt)), "a store left out of program order")
        assert(inflight.forall(_.isWrite), "a store was issued behind an unanswered read")
        assert(inflight.size < bufDepth, s"more than $bufDepth stores in flight")
        assert(inflight.forall(f => window(f.w) == window(w)), "stores to two windows in flight together")
        if (inflight.nonEmpty) pipelined += 1
        mem(w) = applyMask(mem(w), c.data.toLong, c.mask.toInt)
        storeCount += 1
      } else {
        assert(inflight.isEmpty, "a read was issued with a store ack still to come")
      }
      val stall = c.write.toBoolean && stallEvery != 0 && storeCount % stallEvery == 0
      lastDue = math.max(cycle + latency() + (if (stall) stallFor else 0), lastDue + 1)
      inflight.enqueue(Flight(c.write.toBoolean, w, mem(w), lastDue))
      maxStores = math.max(maxStores, inflight.count(_.isWrite))
    }
    fork {
      while (true) {
        while (inflight.isEmpty || cycle < inflight.head.dueAt) cd.waitSampling()
        dut.io.down.rsp.valid #= true    // rsp is a Flow: a single-cycle pulse, the shim is always ready
        dut.io.down.rsp.data  #= (if (inflight.head.isWrite) 0L else inflight.head.rdata)
        cd.waitSampling()
        inflight.dequeue()               // answered: the response was sampled at this edge
        dut.io.down.rsp.valid #= false
      }
    }

    // ── core side: strictly single-outstanding, blocking ──
    def issueCmd(isWrite: Boolean, w: Int, data: Long, mask: Int): Unit = {
      dut.io.up.cmd.valid   #= true
      dut.io.up.cmd.write   #= isWrite
      dut.io.up.cmd.address #= address(w)
      dut.io.up.cmd.data    #= data
      dut.io.up.cmd.mask    #= mask
      cd.waitSamplingWhere(dut.io.up.cmd.ready.toBoolean)
      dut.io.up.cmd.valid #= false
    }
    var awaiting = false                             // the master is waiting for a response
    cd.onSamplings {
      if (dut.io.up.rsp.valid.toBoolean) assert(awaiting, s"[$tag] a response nobody was waiting for")
    }
    def waitRsp(): Long = {
      awaiting = true
      cd.waitSamplingWhere(dut.io.up.rsp.valid.toBoolean)
      awaiting = false
      dut.io.up.rsp.data.toLong & 0xFFFFFFFFL
    }
    def read(w: Int, what: String): Unit = {
      issueCmd(isWrite = false, w, 0, 0xF)
      val got = waitRsp()
      assert(got == ref(w), s"$what read@$w got ${got.toHexString} exp ${ref(w).toHexString}")
    }

    val rnd   = new Random(7)
    val dRnd  = new Random(1)
    val iters = 3000
    var win   = 0
    def runPhase(name: String): Unit = {
      maxStores = 0; pipelined = 0
      for (i <- 0 until iters) {
        if (rnd.nextInt(8) == 0) win = rnd.nextInt(bases.size)   // runs of accesses to one window
        val w = win * NWORDS + rnd.nextInt(NWORDS)
        if (rnd.nextInt(3) == 0) read(w, s"[$name] iter $i")
        else {
          val data = rnd.nextInt().toLong & 0xFFFFFFFFL
          val mask = 1 + rnd.nextInt(15)               // nonzero byte mask
          issuedStores.enqueue((w, data, mask))
          issueCmd(isWrite = true, w, data, mask)
          if (ackStores) waitRsp()                      // local write-ack (value irrelevant)
          ref(w) = applyMask(ref(w), data, mask)
        }
      }
      println(s"[PostedStoreShimSim] [$tag] $name: $pipelined stores pipelined, up to $maxStores in flight")
    }

    ready.setFactor(0.5f); latency = () => 1 + dRnd.nextInt(3)
    runPhase("random")
    assert(pipelined > 0, "no store was ever pipelined")

    ready.setFactor(1.0f); latency = () => 6
    runPhase("bus")
    assert(maxStores == bufDepth, s"a store burst reached $maxStores in flight, not the bound $bufDepth")

    stallEvery = 25
    runPhase("stalled")

    // final sweep: every posted store must have drained correctly
    for (w <- ref.indices) read(w, "final sweep")
    assert(issuedStores.isEmpty && (mem sameElements ref), "a posted store never reached the slave")

    println(s"[PostedStoreShimSim] PASS [$tag] — 3 × $iters random ops over ${bases.size} windows + ${ref.length}-word drain sweep")
  }
}

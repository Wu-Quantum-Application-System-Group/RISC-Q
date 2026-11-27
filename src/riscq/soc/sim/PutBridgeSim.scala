package riscq.soc.sim

import spinal.core._
import spinal.core.sim._
import spinal.lib._
import spinal.lib.bus.tilelink
import spinal.lib.bus.tilelink.DebugId
import spinal.lib.bus.tilelink.fabric.MasterBus
import spinal.lib.bus.tilelink.sim.{IdAllocator, IdCallback, MasterAgent}
import spinal.lib.bus.misc.SizeMapping
import riscq.soc.link.{Put, PutBridge, PutLink}
import riscq.soc.spec.SocSpecMap

import scala.collection.mutable.ArrayBuffer

/**
 * Sign-off for [[PutBridge]] + the far-side demux: drive the bridge's TileLink slave with a
 * `tilelink.sim.MasterAgent` issuing a stream of word stores, and assert
 *
 *   - every accepted TileLink `Put` emerges as exactly one `Flow(Put)` beat, **in order**, with the right
 *     `{address, data}` (the posted-write stream the far side consumes);
 *   - the address demux routes each beat to the correct sub-window, rebased to that window;
 *   - every store **completes** (the bridge acks locally — `putFullData` blocks on the D channel, so a
 *     missing ack would hang the sim); the ack is structurally 1-cycle (`bus.d << rsp.stage()`);
 *   - the **in-stream wait**: a store to `SocSpecMap.waitNode` never leaves on the link, and the puts
 *     behind it leave no earlier than its time and at most a few cycles after — across the 2^32 wrap
 *     too; a marker already due costs the stream a couple of cycles; nothing is held out of reset with
 *     `time` in the upper half of its range.
 *
 * Run with `mill runMain riscq.soc.sim.PutBridgeSim`.
 */
object PutBridgeSim extends App {
  val putAddrWidth = SocSpecMap.putAddrWidth   // the put window: nodes 0..15 = own channels, ≥ 16 = system
  val hubNode     = 0x21               // a system node (≥ SocSpecMap.localNodes): routed to nonLocal
  val gateBase    = 0x00000
  val roBase      = 0x10000
  val winSize     = 0x10000

  case class Dut() extends Component {
    val tlBus = new MasterBus(tilelink.M2sParameters(
      addressWidth = putAddrWidth, dataWidth = 32,
      masters = List(tilelink.M2sAgent(name = this, mapping = List(tilelink.M2sSource(
        id = SizeMapping(0, 4),
        emits = tilelink.M2sTransfers(
          putFull = tilelink.SizeRange(4), putPartial = tilelink.SizeRange(4))))))))

    val time   = in port UInt(32 bits)
    val bridge = PutBridge(putAddrWidth, SocSpecMap.waitNode)
    bridge.up at 0 of tlBus.node
    bridge.time := time

    // the ordered posted stream + two demuxed sub-window streams, re-exported for the sim.
    val cmd  = master port cloneOf(bridge.cmd);          cmd  << bridge.cmd
    val gate = master port Flow(Put(16)); gate << PutLink.demux(bridge.cmd, gateBase, winSize, 16)
    val ro   = master port Flow(Put(16)); ro   << PutLink.demux(bridge.cmd, roBase,   winSize, 16)
    val sys  = master port cloneOf(bridge.cmd);          sys  << PutLink.nonLocal(bridge.cmd, SocSpecMap.localNodes)
  }

  def w16(v: BigInt): Int = (((v & 0xFFFF) << 16) & 0xFFFFFFFFL).toInt

  // an interleaved write stream across both sub-windows (startTime / freq / table / fire).
  val issued: Seq[(Int, Int)] = Seq(
    (gateBase + 0x4100, 0x00000123),     // gate startTime
    (gateBase + 0x0004, w16(1000)),      // gate freq
    (gateBase + 0x0010, w16(50)),        // gate table[0].phase
    (gateBase + 0x0014, w16(9000)),      // gate table[0].amp
    (gateBase + 0x0000, 0),              // gate fire (outId 0)
    (roBase   + 0x4100, 0x00000456),     // readout startTime
    (roBase   + 0x0004, w16(2000)),      // readout freq
    (roBase   + 0x0000, 0),              // readout fire
    (gateBase + 0x0020, w16(77)),        // gate table[1].phase
    ((hubNode << 16) + 0x0004, 0x00000003), // a system put (barrier arrive, count 3) → nonLocal only
    (gateBase + 0x0000, 1)               // gate fire (outId 1)
  )

  SimConfig.compile(Dut()).doSim("putBridge", seed = 42) { dut =>
    val cd = dut.clockDomain
    dut.tlBus.node.bus.a.valid #= false
    // batch time: +1 per cycle, started in the UPPER half of its range — a bridge that compared against
    // an unarmed deadline would hold the first phase below for 2^31 cycles.
    var now = BigInt("F0000000", 16)
    dut.time #= now
    cd.forkStimulus(10)
    cd.onSamplings { now = (now + 1) & 0xFFFFFFFFL; dut.time #= now }
    val beatTime = ArrayBuffer[BigInt]()        // `time` at each posted beat, in order

    // capture every emitted beat on each stream, in order.
    val cmdBeats  = ArrayBuffer[(BigInt, BigInt)]()
    val gateBeats = ArrayBuffer[(BigInt, BigInt)]()
    val roBeats   = ArrayBuffer[(BigInt, BigInt)]()
    val sysBeats  = ArrayBuffer[(BigInt, BigInt)]()
    cd.onSamplings {
      if (dut.sys.valid.toBoolean)  sysBeats  += ((dut.sys.payload.address.toBigInt,  dut.sys.payload.data.toBigInt))
      if (dut.cmd.valid.toBoolean) {
        cmdBeats += ((dut.cmd.payload.address.toBigInt, dut.cmd.payload.data.toBigInt))
        beatTime += dut.time.toBigInt
      }
      if (dut.gate.valid.toBoolean) gateBeats += ((dut.gate.payload.address.toBigInt, dut.gate.payload.data.toBigInt))
      if (dut.ro.valid.toBoolean)   roBeats   += ((dut.ro.payload.address.toBigInt,   dut.ro.payload.data.toBigInt))
    }

    implicit val idAllocator = new IdAllocator(DebugId.width)
    implicit val idCallback  = new IdCallback
    val agent = new MasterAgent(dut.tlBus.node.bus, cd)
    cd.waitSampling(10)

    // issue the stores back-to-back; putFullData blocks on the D ack, so all completing proves the
    // local ack keeps up at one store per request (a stalled bridge would hang here).
    for ((addr, data) <- issued) agent.putInt(0, addr, data)
    cd.waitSampling(20)

    // ── ordered posted stream matches the issued writes (absolute put-window address + data) ──
    val expectedCmd = issued.map { case (a, d) => (BigInt(a), BigInt(d) & 0xFFFFFFFFL) }
    assert(cmdBeats == expectedCmd,
      s"posted Put stream mismatch:\n  got  $cmdBeats\n  want $expectedCmd")

    // ── demux routing: each beat lands in its window, rebased, in order ──
    val expectedGate = issued.filter(_._1 < winSize).map { case (a, d) => (BigInt(a - gateBase), BigInt(d) & 0xFFFFFFFFL) }
    val expectedRo   = issued.filter(p => p._1 >= roBase && p._1 < roBase + winSize)
      .map { case (a, d) => (BigInt(a - roBase), BigInt(d) & 0xFFFFFFFFL) }
    assert(gateBeats == expectedGate, s"gate demux mismatch:\n  got  $gateBeats\n  want $expectedGate")
    assert(roBeats == expectedRo,     s"readout demux mismatch:\n  got  $roBeats\n  want $expectedRo")

    // ── the system put leaves on nonLocal, untouched, and never on a channel window ──
    val expectedSys = issued.filter(_._1 >= (SocSpecMap.localNodes << 16)).map { case (a, d) => (BigInt(a), BigInt(d) & 0xFFFFFFFFL) }
    assert(sysBeats == expectedSys, s"nonLocal mismatch:\n  got  $sysBeats\n  want $expectedSys")

    // every beat is accounted for by exactly one output (no leaks, no duplicates).
    assert(gateBeats.size + roBeats.size + sysBeats.size == cmdBeats.size, "routing dropped or duplicated a beat")

    // ── in-stream wait ──
    val waitAddr = SocSpecMap.waitNode << 16
    val slack    = 4                      // cycles a due put may still take to leave (registered compare)
    def signed(x: BigInt): BigInt = { val m = x & 0xFFFFFFFFL; if (m >= (BigInt(1) << 31)) m - (BigInt(1) << 32) else m }

    /** Issue a marker for `deadline`, then `n` puts; return how late each put left, relative to it. */
    def heldPuts(deadline: BigInt, n: Int): Seq[BigInt] = {
      val first = cmdBeats.size
      agent.putInt(0, waitAddr, (deadline & 0xFFFFFFFFL).toInt)
      for (i <- 0 until n) agent.putInt(0, gateBase + 0x8000 + 4 * i, 0x1000 + i)
      cd.waitSampling(4)
      assert(cmdBeats.size == first + n, s"a wait marker left on the link, or a held put was lost")
      for (i <- 0 until n) assert(cmdBeats(first + i) == ((BigInt(gateBase + 0x8000 + 4 * i), BigInt(0x1000 + i))), "held puts out of order")
      (0 until n).map(i => signed(beatTime(first + i) - deadline))
    }

    // a deadline 60 cycles out: the first put behind it is held to the deadline (the agent issues the
    // later ones one bus round trip apart, so only the first one's time is the bridge's doing).
    val ahead = heldPuts(now + 60, 3)
    assert(ahead.head >= 0 && ahead.head <= slack, s"a held put left $ahead cycles from its deadline")

    // a deadline already passed: nothing is held. (The agent paces its stores at random, so this bounds
    // a stall, not the cycle count — the one idle cycle a due marker costs is measured on the SoC.)
    val before = now
    val past = heldPuts(now - 100, 2)
    val dueCost = now - before
    assert(dueCost <= 60, s"a due marker stalled the stream: marker + 2 puts took $dueCost cycles")
    assert(past.forall(_ > 0))

    while (now < BigInt("FFFFFFD0", 16)) {  // jump the clock to just before the wrap (nothing is held)
      now = BigInt("FFFFFFD0", 16) - 1; cd.waitSampling()
    }
    val wrapped = heldPuts(BigInt(0x20), 2) // the deadline is past the 2^32 wrap
    assert(wrapped.head >= 0 && wrapped.head <= slack, s"across the wrap a held put left $wrapped cycles from its deadline")

    val t2 = now + 80
    val first = cmdBeats.size
    agent.putInt(0, waitAddr, ((now + 30) & 0xFFFFFFFFL).toInt)   // two markers in a row: the later one rules
    val twice = heldPuts(t2, 1)
    assert(cmdBeats.size == first + 1 && twice.head >= 0 && twice.head <= slack, s"second marker: $twice")

    assert(!cmdBeats.exists(_._1 >> 16 == SocSpecMap.waitNode), "a wait marker reached the link")

    println(s"[PutBridgeSim] PASS  putAddrWidth=$putAddrWidth: ${issued.size} TL stores → ordered " +
      s"Put beats (gate ${gateBeats.size}, readout ${roBeats.size}, system ${sysBeats.size}); all acked locally (no stall). " +
      s"In-stream wait: released ${ahead.head} / ${wrapped.head} (wrap) / ${twice.head} cycles after the deadline, " +
      s"a due marker + 2 puts took $dueCost cycles.")
    simSuccess()
  }
}

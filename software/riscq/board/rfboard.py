"""The QICK RF board (ZCU216 "RF board v2": per-channel attenuators, tunable filters, power
switches) over the `rfb_gpio` of an RISCQ_RFB=1 build (vivado-scripts/riscvsoc-bd).

The 13 DB_1V8_* control lines are one AXI GPIO register, bit-banged from the ARM. The chip
protocols — PE43705 attenuator frames, ADMV8818 filter registers and band tables, the MCP23S08
expander that holds the power enables — are QICK's own (`qick.rfboard`, MIT; the `qick` package
ships on this board's image). Its chip classes only ever call the AXI Quad SPI face
`send_m / receive / send_receive_m / en_level / SPI_SSR / config`, and `BoardSelection` only
`gpio.channel1.write(value, mask)`, so those two faces are reproduced here over the GPIO and
QICK's classes run unchanged. Imported lazily by PynqDriver, board side only.

Why it exists: the chips latch their state, but reprogramming the PL glitches the lines (they are
tri-stated with pull-ups during configuration), and a QICK-configured board does not come out of
the riscq overlay load the way it went in (measured 2026-11-08: the time-of-flight level changed
by 11 dB across a reload). Setting the board AFTER the load is the only reliable order."""

from __future__ import annotations

import numpy as np

# rfb_o bit of each line (constraints-rfb.xdc)
PINS = {"PE_SI": 0, "PE_CLK": 1, "PE_LE": 2, "SDI": 3, "SER_CLK": 4, "SEL0": 5, "SEL1": 6,
        "SEL2": 7, "CSn": 8, "BRD_SEL_SEL0": 9, "BRD_SEL_SEL1": 10, "BRD_SEL_SEL2": 11,
        "BRD_SEL": 12}
IDLE = 0x1E0        # the four filter-bus selects high (= C_DOUT_DEFAULT of the GPIO)
GPIO_DATA, GPIO2_DATA = 0x0, 0x8      # AXI GPIO register offsets


class Lines:
    """The output lines as one register — one MMIO write per change — plus the SDO input."""

    def __init__(self, mmio):
        self.mmio, self.value = mmio, IDLE
        self.mmio.write(GPIO_DATA, self.value)

    def set(self, **bits):
        for name, v in bits.items():
            mask = 1 << PINS[name]
            self.value = (self.value | mask) if v else (self.value & ~mask)
        self.mmio.write(GPIO_DATA, self.value)

    def sdo(self) -> int:
        return self.mmio.read(GPIO2_DATA) & 1


class BitBangSpi:
    """QICK's `spi` (axi_quad_spi) face over the lines. `ss[k]` is the line that carries SSR bit
    k (manual slave-select mode: the pins ARE the register). Mode 0 — clock idles low, both sides
    sample on the rising edge; `config(lsb=...)` picks the bit order, as QICK's does."""

    def __init__(self, lines: Lines, clk: str, mosi: str, ss: list, width: int, miso: bool = False):
        self.lines, self.clk, self.mosi, self.ss, self.data_width, self.miso = lines, clk, mosi, ss, width, miso
        self._ssr, self._rx, self.lsb_first = 0, [], False

    def config(self, lsb="lsb", **_):
        self.lsb_first = lsb == "lsb"

    @property
    def SPI_SSR(self):
        return self._ssr

    @SPI_SSR.setter
    def SPI_SSR(self, value):
        self._ssr = int(value)
        self.lines.set(**{name: (self._ssr >> k) & 1 for k, name in enumerate(self.ss)})

    @staticmethod
    def en_level(nch=4, chlist=(0,), en_l="high"):
        ch_en = 0 if en_l == "high" else 2 ** nch - 1
        for c in chlist:
            ch_en = (ch_en | (1 << c)) if en_l == "high" else (ch_en & ~(1 << c))
        return ch_en

    def _xfer(self, word: int) -> int:
        n = self.data_width
        rx = 0
        for b in (range(n) if self.lsb_first else range(n - 1, -1, -1)):
            self.lines.set(**{self.mosi: (word >> b) & 1})
            self.lines.set(**{self.clk: 1})
            if self.miso and self.lines.sdo():
                rx |= 1 << b
            self.lines.set(**{self.clk: 0})
        return rx

    def send_m(self, data, ch_en, cs_t="pulse"):
        data = bytes(data)
        words = (np.frombuffer(data, dtype="<u2").tolist() if self.data_width == 16
                 else np.frombuffer(data, dtype="<u4").tolist() if self.data_width == 32 else list(data))
        prev = self._ssr
        if cs_t != "pulse":
            self.SPI_SSR = ch_en
        for w in words:
            self._rx.append(self._xfer(int(w)))
            if cs_t == "pulse":           # the attenuators' latch-enable pulse after each word
                self.SPI_SSR = ch_en
                self.SPI_SSR = prev
        if cs_t != "pulse":
            self.SPI_SSR = prev

    def receive(self) -> bytes:
        rx, self._rx = self._rx, []
        if self.data_width == 16:
            return np.array(rx, dtype="<u2").tobytes()
        if self.data_width == 32:
            return np.array(rx, dtype="<u4").tobytes()
        return bytes(rx)

    def send_receive_m(self, data, ch_en, cs_t="pulse") -> bytes:
        self.send_m(data, ch_en, cs_t)
        return self.receive()


class _BoardSelGpio:
    """QICK's `BoardSelection` writes a 4-bit axi_gpio: bits 2:0 the card, bit 3 the enable."""

    def __init__(self, lines: Lines):
        self.lines, self.channel1 = lines, self

    def write(self, value, mask):
        self.lines.set(BRD_SEL_SEL0=value & 1, BRD_SEL_SEL1=(value >> 1) & 1,
                       BRD_SEL_SEL2=(value >> 2) & 1, BRD_SEL=(value >> 3) & 1)


class RFBoard:
    """QICK's `RFQickSoc216V1.rfb_config` card scan on the bit-banged buses (the RF cards only; the
    DC cards and the bias DACs are not driven). DAC `i` of the riscq flat numbering is tile i/4 =
    card i/4, chain i%4; ADC `i` is tile i/4 block i%4 → card 2·(tile−1) + block/2, chain block%2
    (only ADC tiles 225 and 226 reach the RF board)."""

    def __init__(self, mmio):
        from qick.rfboard import AdcRfCard216, BoardSelection, DacRfCard216, GpioMCP23S08
        self.lines = Lines(mmio)
        self.attn_spi = BitBangSpi(self.lines, clk="PE_CLK", mosi="PE_SI", ss=["PE_LE"], width=16)
        self.attn_spi.config(lsb="lsb")
        self.filter_spi = BitBangSpi(self.lines, clk="SER_CLK", mosi="SDI", miso=True,
                                     ss=["SEL0", "SEL1", "SEL2", "CSn"], width=8)
        self.filter_spi.config(lsb="msb")
        self.board_sel = BoardSelection(_BoardSelGpio(self.lines))
        self.dac_cards, self.adc_cards, self.card_ids = [], [], {}
        for card_num in range(4):
            with self.board_sel.enable_context(board_id=card_num):
                gpio = GpioMCP23S08(self.filter_spi, ch_en=4, dev_addr=0, iodir=0xf0)
                card_id = gpio.read_reg("GPIO_REG") >> 4
                self.card_ids[f"dac{card_num}"] = card_id
                self.dac_cards.append(DacRfCard216(card_num, self, gpio) if card_id == 3 else None)
        for card_num in range(4):
            with self.board_sel.enable_context(board_id=card_num + 4):
                gpio = GpioMCP23S08(self.filter_spi, ch_en=2, dev_addr=0, iodir=0xf0)
                card_id = gpio.read_reg("GPIO_REG") >> 4
                self.card_ids[f"adc{card_num}"] = card_id
                self.adc_cards.append(AdcRfCard216(card_num, self, gpio) if card_id == 2 else None)

    def info(self) -> dict:
        return {"card_ids": self.card_ids,
                "dac_rf_cards": [i for i, c in enumerate(self.dac_cards) if c is not None],
                "adc_rf_cards": [i for i, c in enumerate(self.adc_cards) if c is not None]}

    def set_dac(self, dac: int, att1: float, att2: float, filter: dict | None = None) -> None:
        card = self.dac_cards[dac // 4]
        if card is None:
            raise ValueError(f"DAC {dac}: no RF-Out card on DAC slot {dac // 4}")
        chain = card.chains[dac % 4]
        chain.enable_rf(att1, att2)
        if filter:
            chain.set_filter(**filter)

    def set_adc(self, adc: int, att: float, filter: dict | None = None) -> None:
        tile, block = divmod(adc, 4)
        card = self.adc_cards[2 * (tile - 1) + block // 2] if tile in (1, 2) else None
        if card is None:
            raise ValueError(f"ADC {adc}: no RF-In card reaches tile {224 + tile} block {block}")
        chain = card.chains[block % 2]
        chain.enable_rf(att)
        if filter:
            chain.set_filter(**filter)

    def apply(self, cfg: dict) -> None:
        """board.json `rfb`: {"dac": {"<i>": {"att": [a1, a2], "filter": {fc, bw, ftype}}},
        "adc": {"<i>": {"att": a, "filter": {...}}}} — filters in GHz, as QICK's calls take them."""
        for i, d in (cfg.get("dac") or {}).items():
            self.set_dac(int(i), *d["att"], filter=d.get("filter"))
        for i, d in (cfg.get("adc") or {}).items():
            self.set_adc(int(i), d["att"], filter=d.get("filter"))

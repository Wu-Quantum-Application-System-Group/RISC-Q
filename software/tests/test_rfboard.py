"""The bit-banged RF-board buses (riscq/board/rfboard.py) against a decoder on the GPIO register:
what QICK's chip classes write through `send_m` must come out on the lines as the AXI Quad SPI
would put it — mode 0, LSB-first 16-bit attenuator frames latched by a PE_LE pulse, MSB-first
8-bit filter-bus bytes under a held select pattern, MISO sampled on the rising edge."""

from riscq.board.rfboard import GPIO2_DATA, GPIO_DATA, IDLE, PINS, BitBangSpi, Lines, _BoardSelGpio


class FakeGpio:
    """Records every register write and decodes the SPI buses from the line transitions."""

    def __init__(self, sdo_bits=()):
        self.value, self.writes, self.sdo_bits = IDLE, [], list(sdo_bits)

    def write(self, off, value):
        assert off == GPIO_DATA
        self.writes.append(value)
        self.value = value

    def read(self, off):
        assert off == GPIO2_DATA
        return self.sdo_bits.pop(0) if self.sdo_bits else 0

    def frames(self, clk, mosi, ss):
        """(bits on `mosi` at each rising edge of `clk`, the `ss` lines' levels then) per edge."""
        out, prev = [], IDLE
        for v in self.writes:
            if (v >> PINS[clk]) & 1 and not (prev >> PINS[clk]) & 1:
                out.append(((v >> PINS[mosi]) & 1, tuple((v >> PINS[s]) & 1 for s in ss)))
            prev = v
        return out


def test_attenuator_frame_is_lsb_first_and_latched_by_a_pulse():
    g = FakeGpio()
    spi = BitBangSpi(Lines(g), clk="PE_CLK", mosi="PE_SI", ss=["PE_LE"], width=16)
    spi.config(lsb="lsb")
    spi.send_receive_m(bytes([40, 7]), spi.en_level(1, [0], "high"), "pulse")   # 10 dB, address 7
    edges = g.frames("PE_CLK", "PE_SI", ["PE_LE"])
    word = sum(bit << i for i, (bit, _) in enumerate(edges))
    assert len(edges) == 16 and word == 40 | (7 << 8)
    assert all(le == (0,) for _, le in edges)                   # LE low while shifting
    le = [(v >> PINS["PE_LE"]) & 1 for v in g.writes]
    assert le[-2:] == [1, 0] and sum(le) == 1                   # one pulse, after the word
    assert g.value == IDLE


def test_filter_bus_bytes_are_msb_first_under_a_held_select_and_miso_is_sampled():
    g = FakeGpio(sdo_bits=[0] * 16 + [1, 0, 1, 0, 0, 1, 1, 0])   # third byte reads 0xA6
    spi = BitBangSpi(Lines(g), clk="SER_CLK", mosi="SDI", miso=True,
                     ss=["SEL0", "SEL1", "SEL2", "CSn"], width=8)
    spi.config(lsb="msb")
    spi.SPI_SSR = 0xFF
    got = spi.send_receive_m(bytes([0x41, 0x09, 0x00]), 4, "")   # MCP23S08 read of GPIO_REG
    edges = g.frames("SER_CLK", "SDI", ["SEL0", "SEL1", "SEL2", "CSn"])
    assert len(edges) == 24
    bits = [b for b, _ in edges]
    assert [int("".join(map(str, bits[i:i + 8])), 2) for i in (0, 8, 16)] == [0x41, 0x09, 0x00]
    assert all(sel == (0, 0, 1, 0) for _, sel in edges)         # SSR 4 = 0b0100 on the lines
    assert got == bytes([0, 0, 0xA6])
    assert g.value & (0xF << PINS["SEL0"]) == 0xF << PINS["SEL0"]   # selects back to 0xF


def test_board_select_drives_the_card_lines():
    g = FakeGpio()
    _BoardSelGpio(Lines(g)).write((1 << 3) + 5, 0xF)
    v = g.value
    assert [(v >> PINS[n]) & 1 for n in ("BRD_SEL_SEL0", "BRD_SEL_SEL1", "BRD_SEL_SEL2", "BRD_SEL")] == [1, 0, 1, 1]

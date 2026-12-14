"""Check a locally supplied raw DDR3 SO-DIMM SPD against the selected MIG profile."""

from binascii import crc_hqx
from hashlib import sha256
from xml.etree import ElementTree


def decode_spd(blob):
    # JEDEC DDR3 Annex K, rev 1.1. The serial number and vendor bytes are private.
    if (
        len(blob) != 256
        or blob[1] >> 4 != 1
        or blob[2] != 0x0B
        or blob[3] != 3
        or blob[0] & 0x70 != 0x10
        or blob[0] & 15 not in (1, 2, 3)
    ):
        raise ValueError("unsupported_ddr3_sodimm_spd")
    end = 117 if blob[0] & 0x80 else 126
    if crc_hqx(blob[:end], 0) != int.from_bytes(blob[126:128], "little"):
        raise ValueError("spd_crc_mismatch")
    if blob[4] not in (4, 5) or blob[7] not in (1, 9) or blob[8] != 3 or blob[63] not in (0, 1):
        raise ValueError("unsupported_sodimm_geometry")
    ranks = 1 + (blob[7] >> 3)
    rows = 12 + ((blob[5] >> 3) & 7)
    cols = 9 + (blob[5] & 7)
    density = 256 << blob[4]
    if (
        blob[5] & 0xC0
        or (1 << (rows + cols + 3)) * 8 != density * 2**20
        or blob[6] & 0xF9
        or (ranks == 1 and blob[63])
        or not all((blob[9] >> 4, blob[9] & 15, blob[10], blob[11], blob[12], blob[16]))
    ):
        raise ValueError("inconsistent_spd_geometry_voltage_or_timebase")
    mtb = 1000 * blob[10] / blob[11]
    ftb = (blob[9] >> 4) / (blob[9] & 15)

    def timing(index, offset):
        return mtb * blob[index] + ftb * int.from_bytes(
            blob[offset : offset + 1], "little", signed=True
        )

    mask = int.from_bytes(blob[14:16], "little")
    clocks = timing(12, 34), timing(16, 35)
    if min(clocks) <= 0 or mask & 0x8000:
        raise ValueError("invalid_spd_timing")
    return dict(
        sha256=sha256(blob).hexdigest(),
        crc_bytes=end,
        rows=rows,
        columns=cols,
        ranks=ranks,
        bus_width=64,
        die_width=8,
        die_mbit=density,
        capacity_bytes=density * 2**20 * ranks,
        mirrored=bool(blob[63]),
        min_tck_ps=clocks[0],
        min_taa_ps=clocks[1],
        cas=[i + 4 for i in range(15) if mask & (1 << i)],
    )


def check_spd(blob, mig, ranks):
    actual = decode_spd(blob)
    root = ElementTree.fromstring(mig)

    def tag(name):
        values = root.findall(".//" + name)
        if len(values) != 1 or not values[0].text:
            raise ValueError("invalid_mig_spd_field:" + name)
        return values[0].text

    mirror = tag("emrMirrorSelection")
    if (
        mirror not in ("Enable", "Disable")
        or tag("MemoryVoltage") != "1.5V"
        or tag("BankAddress") != "3"
    ):
        raise ValueError("unsupported_mig_spd_binding")
    expected = dict(
        ranks=ranks,
        bus_width=int(tag("DataWidth")),
        rows=int(tag("RowAddress")),
        columns=int(tag("ColAddress")),
        capacity_bytes=int(tag("C0_MEM_SIZE")),
        mirrored=mirror == "Enable",
    )
    for key, value in expected.items():
        if actual[key] != value:
            raise ValueError("spd_mig_mismatch:" + key)
    tck = int(tag("TimePeriod"))
    latency = int(tag("mrCasLatency"))
    if (
        latency not in actual["cas"]
        or tck < actual["min_tck_ps"]
        or latency * tck < actual["min_taa_ps"]
    ):
        raise ValueError("spd_mig_speed_or_latency_mismatch")
    return actual

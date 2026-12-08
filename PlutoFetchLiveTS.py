"""Normalize MPEG-TS clocks and continuity across live HLS segments."""

TS = 188
MASK = (1 << 33) - 1
HALF = 1 << 32


def _read_stamp(data, pos):
    a, b, c, d, e = data[pos:pos + 5]
    return (((a >> 1) & 7) << 30) | (b << 22) | ((c >> 1) << 15) | (d << 7) | (e >> 1)


def _write_stamp(data, pos, value):
    value &= MASK
    data[pos] = (data[pos] & 0xf0) | (((value >> 30) & 7) << 1) | 1
    data[pos + 1] = (value >> 22) & 255
    data[pos + 2] = (((value >> 15) & 127) << 1) | 1
    data[pos + 3] = (value >> 7) & 255
    data[pos + 4] = ((value & 127) << 1) | 1


def _read_pcr(data, pos):
    return (
        data[pos] << 25 |
        data[pos + 1] << 17 |
        data[pos + 2] << 9 |
        data[pos + 3] << 1 |
        data[pos + 4] >> 7
    )


def _write_pcr(data, pos, value):
    value &= MASK
    data[pos] = (value >> 25) & 255
    data[pos + 1] = (value >> 17) & 255
    data[pos + 2] = (value >> 9) & 255
    data[pos + 3] = (value >> 1) & 255
    data[pos + 4] = (data[pos + 4] & 127) | ((value & 1) << 7)


def _media_clock(data):
    first_pcr = None

    for i in range(0, len(data), TS):
        afc = (data[i + 3] >> 4) & 3

        if afc in (2, 3) and data[i + 4] >= 7 and data[i + 5] & 0x10:
            if first_pcr is None:
                first_pcr = _read_pcr(data, i + 6)

        if not (data[i + 1] & 0x40) or afc not in (1, 3):
            continue

        pos = i + 4 + (1 + data[i + 4] if afc == 3 else 0)

        if pos + 14 > i + TS or data[pos:pos + 3] != b"\x00\x00\x01":
            continue

        flags = data[pos + 7]

        if flags & 0x40 and pos + 19 <= i + TS:
            return _read_stamp(data, pos + 14)

        if flags & 0x80:
            return _read_stamp(data, pos + 9)

    return first_pcr


def _fix_block(blob, offset, counters):
    data = bytearray(blob)

    if len(data) % TS:
        raise ValueError("Live segment is not TS-aligned")

    for i in range(0, len(data), TS):
        if data[i] != 0x47:
            raise ValueError("Invalid MPEG-TS sync byte")

        pid = ((data[i + 1] & 31) << 8) | data[i + 2]
        afc = (data[i + 3] >> 4) & 3

        if afc == 0:
            raise ValueError("Invalid MPEG-TS adaptation field control")

        counter = counters.get(pid, 0)

        if afc & 1:
            data[i + 3] = (data[i + 3] & 0xf0) | counter
            counters[pid] = (counter + 1) & 15
        else:
            data[i + 3] = (data[i + 3] & 0xf0) | ((counter - 1) & 15)

        if afc in (2, 3) and data[i + 4] >= 7 and data[i + 5] & 0x10:
            pos = i + 6
            _write_pcr(data, pos, _read_pcr(data, pos) + offset)

        if not (data[i + 1] & 0x40) or afc not in (1, 3):
            continue

        pos = i + 4 + (1 + data[i + 4] if afc == 3 else 0)

        if pos + 14 > i + TS or data[pos:pos + 3] != b"\x00\x00\x01":
            continue

        flags = data[pos + 7]

        if flags & 0x80:
            _write_stamp(
                data, pos + 9,
                _read_stamp(data, pos + 9) + offset
            )

        if flags & 0x40 and pos + 19 <= i + TS:
            _write_stamp(
                data, pos + 14,
                _read_stamp(data, pos + 14) + offset
            )

    return bytes(data)


class ClockRepair:
    def __init__(self):
        self.next_pts = 90000
        self.counters = [{}, {}]
        self.segments = 0

    def normalize(self, video, audio, duration):
        blobs = [video] if audio is None else [video, audio]
        clocks = [_media_clock(blob) for blob in blobs]

        if any(clock is None for clock in clocks):
            raise RuntimeError("No PCR/DTS/PTS clock found in live segment")

        reference = clocks[0]
        output = []

        for index, (blob, clock) in enumerate(zip(blobs, clocks)):
            relative = ((clock - reference + HALF) & MASK) - HALF

            if abs(relative) > 90000:
                relative = 0

            wanted = self.next_pts + relative
            offset = (wanted - clock) & MASK

            output.append(
                _fix_block(blob, offset, self.counters[index])
            )

        self.next_pts += max(9000, round(float(duration) * 90000))
        self.segments += 1

        return (
            output[0],
            output[1] if len(output) == 2 else None
        )

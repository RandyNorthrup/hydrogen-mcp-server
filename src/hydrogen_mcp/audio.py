"""Read-only facts about audio files: container headers and PCM peak level.

Covers every format Hydrogen renders: WAV, Wave64, AIFF, AU, CAF, FLAC, Ogg Vorbis,
Opus, MP3 and VOC. Nothing is decoded, so peak level exists for PCM and float data only.
"""

import sys
from array import array
from collections.abc import Iterator
from math import isfinite, log10
from pathlib import Path
from struct import unpack
from typing import BinaryIO

PCM = 1
IEEE_FLOAT = 3
EXTENSIBLE = 0xFFFE
RF64_SIZE = 0xFFFFFFFF
HEADER_BYTES = 4096
MAX_CHUNKS = 10_000
MAX_FRAME_BYTES = 1024
MAX_PEAK_BYTES = 512 * 1024 * 1024
SCAN_BYTES = 1 << 20
OGG_PAGE_BYTES = 65_307
OPUS_RATE = 48_000
MAX_MP3_SCAN_BYTES = 256 * 1024 * 1024
VOC_MAGIC = b"Creative Voice File\x1a"
AU_ENCODINGS = {
    1: ("mu-law", 1),
    2: ("pcm", 1),
    3: ("pcm", 2),
    4: ("pcm", 3),
    5: ("pcm", 4),
    6: ("float", 4),
    7: ("float", 8),
    27: ("a-law", 1),
}
MP3_RATES = {
    3: (44_100, 48_000, 32_000),
    2: (22_050, 24_000, 16_000),
    0: (11_025, 12_000, 8000),
}
MP3_KBPS = {
    True: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    False: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
Details = dict[str, object]


def _details(
    kind: str, encoding: str, channels: int, rate: int, bits: int | None, frames: int
) -> Details:
    if channels < 1 or rate < 1:
        raise ValueError("The audio header has no channels or sample rate.")
    return {
        "format": kind,
        "encoding": encoding,
        "channels": channels,
        "sample_rate": rate,
        "bit_depth": bits,
        "frames": frames,
        "duration_seconds": round(frames / rate, 6),
        "peak": None,
        "peak_dbfs": None,
        "silent": None,
    }


def _header(stream: BinaryIO, length: int) -> bytes:
    """Read the start of a chunk. A hostile length never becomes a large read."""
    return stream.read(min(max(length, 0), HEADER_BYTES))


def _block_peak(
    data: bytes, encoding: str, width: int, big: bool, signed: bool
) -> float:
    """Return the largest sample magnitude in a block, where 1.0 is full scale."""
    if width == 1:
        if signed:
            small = array("b")
            small.frombytes(data)
            return max(max(small), -min(small)) / 128
        # 8-bit WAV is unsigned with its midpoint at 128.
        return max(max(data) - 128, 128 - min(data)) / 128
    swap = big != (sys.byteorder == "big")
    if encoding == "float":
        floats = array("f" if width == 4 else "d")
        floats.frombytes(data)
        if swap:
            floats.byteswap()
        return max((abs(value) for value in floats if isfinite(value)), default=0.0)
    if width == 3:  # Widen to 32 bits. The sample fills the upper three bytes.
        low, middle, high = (2, 1, 0) if big else (0, 1, 2)
        widened = bytearray(len(data) // 3 * 4)
        widened[1::4], widened[2::4], widened[3::4] = (
            data[low::3],
            data[middle::3],
            data[high::3],
        )
        data, width, swap = bytes(widened), 4, sys.byteorder == "big"
    samples = array("h" if width == 2 else "i")
    samples.frombytes(data)
    if swap:
        samples.byteswap()
    return max(max(samples), -min(samples)) / (1 << (8 * width - 1))


def _measure(
    details: Details,
    stream: BinaryIO,
    frame_bytes: int,
    *,
    big: bool = False,
    signed_bytes: bool = True,
) -> Details:
    """Add peak level for PCM or float samples that start at the stream position."""
    channels, frames = details["channels"], details["frames"]
    encoding = str(details["encoding"])
    if not isinstance(channels, int) or not isinstance(frames, int):
        return details
    width = frame_bytes // channels
    measurable = (encoding == "pcm" and width in {1, 2, 3, 4}) or (
        encoding == "float" and width in {4, 8}
    )
    if (
        not measurable
        or width * channels != frame_bytes
        or not 0 < frame_bytes <= MAX_FRAME_BYTES
        or not 0 < frames * frame_bytes <= MAX_PEAK_BYTES
    ):
        return details
    peak = 0.0
    remaining = frames
    while remaining > 0:
        data = stream.read(
            min(remaining, max(1, SCAN_BYTES // frame_bytes)) * frame_bytes
        )
        usable = len(data) - len(data) % frame_bytes
        if usable == 0:
            break
        peak = max(peak, _block_peak(data[:usable], encoding, width, big, signed_bytes))
        remaining -= usable // frame_bytes
    if encoding == "pcm":
        peak = min(peak, 1.0)
    details["peak"] = round(peak, 6)
    details["peak_dbfs"] = round(20 * log10(peak), 2) if peak > 0 else None
    details["silent"] = peak == 0
    return details


def _riff_chunks(stream: BinaryIO, wide: bool) -> Iterator[tuple[bytes, int]]:
    """Yield chunk names and data lengths of a WAV file, or of a Wave64 file when wide."""
    head, align = (24, 8) if wide else (8, 2)
    for _ in range(MAX_CHUNKS):
        header = stream.read(head)
        if len(header) < head:
            return
        length = int.from_bytes(header[16:] if wide else header[4:], "little")
        length -= head if wide else 0
        if length < 0:
            return
        start = stream.tell()
        yield header[:4], length
        stream.seek(start + length + -length % align)


def _wav(stream: BinaryIO, size: int, wide: bool) -> Details:
    layout: tuple[int, int, int, int, int] | None = None
    wide_data: int | None = None
    for name, length in _riff_chunks(stream, wide):
        if name == b"ds64":
            wide_data = int.from_bytes(_header(stream, length)[8:16], "little")
        elif name == b"fmt ":
            body = _header(stream, length)
            if len(body) < 16:
                break
            tag, channels, rate, _, frame_bytes, bits = unpack("<HHIIHH", body[:16])
            if tag == EXTENSIBLE and len(body) >= 26:
                tag = int.from_bytes(body[24:26], "little")
            layout = (tag, channels, rate, frame_bytes, bits)
        elif name == b"data" and layout is not None:
            tag, channels, rate, frame_bytes, bits = layout
            if frame_bytes < 1:
                break
            if length == RF64_SIZE and wide_data is not None:
                length = wide_data
            frames = min(length, size - stream.tell()) // frame_bytes
            encoding = {PCM: "pcm", IEEE_FLOAT: "float"}.get(tag, f"format {tag}")
            details = _details(
                "wave64" if wide else "wav", encoding, channels, rate, bits, frames
            )
            return _measure(details, stream, frame_bytes, signed_bytes=False)
    raise ValueError("The WAV file has no usable format and data chunks.")


def _extended(data: bytes) -> float:
    """Decode the 80-bit sample rate of an AIFF common chunk."""
    exponent = int.from_bytes(data[:2], "big") & 0x7FFF
    mantissa = int.from_bytes(data[2:10], "big")
    return float(mantissa * 2.0 ** (exponent - 16383 - 63)) if mantissa else 0.0


def _aiff(stream: BinaryIO, compressed: bool) -> Details:
    details: Details | None = None
    frame_bytes = 0
    big = True
    for _ in range(MAX_CHUNKS):
        header = stream.read(8)
        if len(header) < 8:
            break
        name, length = header[:4], int.from_bytes(header[4:], "big")
        start = stream.tell()
        if name == b"COMM":
            body = _header(stream, length)
            if len(body) < 18:
                break
            channels, frames, bits = unpack(">hIh", body[:8])
            encoding = "pcm"
            if compressed and len(body) >= 22:
                codec = body[18:22].decode("ascii", errors="replace").strip().lower()
                big = codec != "sowt"
                encoding = {"none": "pcm", "sowt": "pcm", "fl32": "float"}.get(
                    codec, codec
                )
            rate = round(_extended(body[8:18]))
            details = _details("aiff", encoding, channels, rate, bits, frames)
            frame_bytes = max(channels, 0) * ((bits + 7) // 8)
        elif name == b"SSND" and details is not None:
            offset = int.from_bytes(_header(stream, 8)[:4], "big")
            stream.seek(offset, 1)
            return _measure(details, stream, frame_bytes, big=big)
        stream.seek(start + length + length % 2)
    if details is None:
        raise ValueError("The AIFF file has no usable common chunk.")
    return details


def _flac(stream: BinaryIO) -> Details:
    header = stream.read(4)
    body = stream.read(34)
    if len(header) < 4 or header[0] & 0x7F or len(body) < 34:
        raise ValueError("The FLAC file has no stream information block.")
    packed = int.from_bytes(body[10:18], "big")
    return _details(
        "flac",
        "flac",
        ((packed >> 41) & 7) + 1,
        packed >> 44,
        ((packed >> 36) & 31) + 1,
        packed & ((1 << 36) - 1),
    )


def _au(stream: BinaryIO, size: int) -> Details:
    header = stream.read(20)
    if len(header) < 20:
        raise ValueError("The AU file has no complete header.")
    offset, length, code, rate, channels = unpack(">5I", header)
    encoding, width = AU_ENCODINGS.get(code, (f"encoding {code}", 0))
    if width == 0 or channels < 1 or offset < 24:
        raise ValueError("The AU file uses an unsupported encoding.")
    available = max(0, size - offset)
    frames = (available if length == RF64_SIZE else min(length, available)) // (
        width * channels
    )
    details = _details("au", encoding, channels, rate, width * 8, frames)
    stream.seek(offset)
    return _measure(details, stream, width * channels, big=True)


def _caf(stream: BinaryIO, size: int) -> Details:
    stream.seek(8)
    described: tuple[float, bytes, int, int, int, int, int] | None = None
    data_bytes = data_start = 0
    packet_frames: int | None = None
    for _ in range(MAX_CHUNKS):
        header = stream.read(12)
        if len(header) < 12:
            break
        name, length = header[:4], int.from_bytes(header[4:], "big", signed=True)
        start = stream.tell()
        if length < 0:  # The data chunk may run to the end of the file.
            length = size - start
        if name == b"desc":
            body = _header(stream, length)
            if len(body) < 32:
                break
            described = unpack(">d4s5I", body[:32])
        elif name == b"data":
            data_bytes, data_start = max(0, length - 4), start + 4
        elif name == b"pakt":
            body = _header(stream, length)
            if len(body) >= 16:
                packet_frames = int.from_bytes(body[8:16], "big", signed=True)
        stream.seek(start + length)
    if described is None:
        raise ValueError("The CAF file has no audio description chunk.")
    rate, codec, flags, packet_bytes, frames_per_packet, channels, bits = described
    encoding = codec.decode("ascii", errors="replace").strip().lower()
    if encoding == "lpcm":
        encoding = "float" if flags & 1 else "pcm"
    frames = packet_frames if packet_frames is not None else 0
    if packet_bytes and frames_per_packet:
        frames = data_bytes // packet_bytes * frames_per_packet
    details = _details("caf", encoding, channels, round(rate), bits or None, frames)
    stream.seek(data_start)
    return _measure(details, stream, packet_bytes, big=not flags & 2)


def _ogg(stream: BinaryIO, size: int) -> Details:
    page = stream.read(HEADER_BYTES)
    if len(page) < 28 or page[4] != 0:
        raise ValueError("The Ogg file has no readable first page.")
    serial = page[14:18]
    packet = page[27 + page[26] :]
    if packet.startswith(b"\x01vorbis") and len(packet) >= 16:
        kind, channels, skip = "vorbis", packet[11], 0
        rate = int.from_bytes(packet[12:16], "little")
    elif packet.startswith(b"OpusHead") and len(packet) >= 12:
        kind, channels, rate = "opus", packet[9], OPUS_RATE
        skip = int.from_bytes(packet[10:12], "little")
    else:
        raise ValueError("The Ogg file holds neither Vorbis nor Opus audio.")
    # The last page of the stream carries the position of its final sample.
    stream.seek(max(0, size - 2 * OGG_PAGE_BYTES))
    tail = stream.read()
    position = 0
    index = tail.rfind(b"OggS")
    while index >= 0:
        if tail[index + 14 : index + 18] == serial:
            position = int.from_bytes(
                tail[index + 6 : index + 14], "little", signed=True
            )
            break
        index = tail.rfind(b"OggS", 0, index)
    return _details("ogg", kind, channels, rate, None, max(0, position - skip))


def _mp3_frame(header: bytes) -> tuple[int, int, int, int, bool] | None:
    """Decode a Layer III frame header: byte length, sample rate, channels, samples."""
    if len(header) < 4 or header[0] != 0xFF or header[1] & 0xE0 != 0xE0:
        return None
    version, layer = (header[1] >> 3) & 3, (header[1] >> 1) & 3
    kbps_index, rate_index = header[2] >> 4, (header[2] >> 2) & 3
    if version == 1 or layer != 1 or kbps_index in {0, 15} or rate_index == 3:
        return None
    first = version == 3
    rate = MP3_RATES[version][rate_index]
    samples = 1152 if first else 576
    length = samples // 8 * MP3_KBPS[first][kbps_index] * 1000 // rate
    channels = 1 if header[3] >> 6 == 3 else 2
    return length + ((header[2] >> 1) & 1), rate, channels, samples, first


def _mp3(stream: BinaryIO, size: int) -> Details:
    start = 0
    tag = stream.read(10)
    if tag[:3] == b"ID3" and len(tag) == 10:
        start = 10 + (tag[6] << 21 | tag[7] << 14 | tag[8] << 7 | tag[9])
        start += 10 if tag[5] & 0x10 else 0
    stream.seek(start)
    window = stream.read(HEADER_BYTES)
    offset = next(
        (
            index
            for index in range(max(0, len(window) - 3))
            if _mp3_frame(window[index : index + 4]) is not None
        ),
        None,
    )
    first = None if offset is None else _mp3_frame(window[offset : offset + 4])
    if offset is None or first is None:
        raise ValueError("The MP3 file has no Layer III audio frame.")
    length, rate, channels, samples, mpeg1 = first
    frame = window[offset : offset + length]
    side = (32 if channels == 2 else 17) if mpeg1 else (17 if channels == 2 else 9)
    # A cleared protection bit puts a two-byte checksum in front of the side information.
    checksum = 0 if frame[1] & 1 else 2
    info = frame[4 + checksum + side :]
    if info[:4] in {b"Xing", b"Info"} and len(info) >= 12 and info[7] & 1:
        total = int.from_bytes(info[8:12], "big") * samples
        cursor = 12 + (4 if info[7] & 2 else 0) + (100 if info[7] & 4 else 0)
        cursor += 4 if info[7] & 8 else 0
        encoder = info[cursor : cursor + 24]
        if encoder[:4] in {b"LAME", b"Lavc", b"Lavf"} and len(encoder) == 24:
            # Encoder delay and end padding, twelve bits each, are not part of the audio.
            total -= encoder[21] << 4 | encoder[22] >> 4
            total -= (encoder[22] & 15) << 8 | encoder[23]
        return _details("mp3", "mp3", channels, rate, None, max(0, total))
    # No length header: count the frames. The file is read once, within a fixed budget.
    if size - start - offset > MAX_MP3_SCAN_BYTES:
        raise ValueError("The MP3 file has no length header and exceeds 256 MiB.")
    stream.seek(start + offset)
    data = stream.read()
    total = position = 0
    while (current := _mp3_frame(data[position : position + 4])) is not None:
        if position + current[0] > len(data):
            break
        total += current[3]
        position += current[0]
    return _details("mp3", "mp3", channels, rate, None, total)


def _voc(stream: BinaryIO, size: int) -> Details:
    stream.seek(len(VOC_MAGIC))
    position = int.from_bytes(stream.read(2), "little")
    rate = channels = 0
    bits = 8
    data_bytes = 0
    extended: tuple[int, int] | None = None
    for _ in range(MAX_CHUNKS):
        stream.seek(position)
        header = stream.read(4)
        if len(header) < 4 or header[0] == 0:
            break
        kind, length = header[0], int.from_bytes(header[1:], "little")
        body = _header(stream, min(length, 12))
        if kind == 8 and len(body) >= 4:
            extended = (int.from_bytes(body[:2], "little"), body[3] + 1)
        elif kind == 1 and len(body) >= 2:
            if extended is not None:
                channels = extended[1]
                rate = 256_000_000 // (65_536 - extended[0]) // channels
            else:
                rate, channels = 1_000_000 // (256 - body[0]), 1
            bits = 16 if body[1] == 4 else 8
            data_bytes += max(0, min(length, size - position - 4) - 2)
        elif kind == 9 and len(body) >= 12:
            rate, bits, channels = int.from_bytes(body[:4], "little"), body[4], body[5]
            data_bytes += max(0, min(length, size - position - 4) - 12)
        elif kind == 2:
            data_bytes += max(0, min(length, size - position - 4))
        position += 4 + length
    if channels < 1 or bits not in {8, 16}:
        raise ValueError("The VOC file has no supported sound data block.")
    return _details(
        "voc", "pcm", channels, rate, bits, data_bytes // (channels * bits // 8)
    )


def audio_details(path: Path) -> Details:
    """Describe an audio file in any format Hydrogen renders.

    Peak level and silence are measured for PCM and float samples in WAV, Wave64,
    AIFF, AU and CAF files of up to 512 MiB.
    """
    size = path.stat().st_size
    with path.open("rb") as stream:
        head = stream.read(len(VOC_MAGIC))
        stream.seek(0)
        magic = head[:4]
        if magic == b"fLaC":
            stream.seek(4)
            details = _flac(stream)
        elif magic in {b"RIFF", b"RF64"} and head[8:12] == b"WAVE":
            stream.seek(12)
            details = _wav(stream, size, wide=False)
        elif magic == b"riff" and head[4:16] == bytes.fromhex(
            "2e91cf11a5d628db04c10000"
        ):
            stream.seek(40)
            details = _wav(stream, size, wide=True)
        elif magic == b"FORM" and head[8:12] in {b"AIFF", b"AIFC"}:
            stream.seek(12)
            details = _aiff(stream, head[8:12] == b"AIFC")
        elif magic == b".snd":
            stream.seek(4)
            details = _au(stream, size)
        elif magic == b"caff":
            details = _caf(stream, size)
        elif magic == b"OggS":
            details = _ogg(stream, size)
        elif head == VOC_MAGIC:
            details = _voc(stream, size)
        elif magic[:3] == b"ID3" or _mp3_frame(magic) is not None:
            details = _mp3(stream, size)
        else:
            raise ValueError(
                "Audio details are available for WAV, Wave64, AIFF, AU, CAF, FLAC, "
                "Ogg Vorbis, Opus, MP3 and VOC files."
            )
    return {**details, "bytes": size}

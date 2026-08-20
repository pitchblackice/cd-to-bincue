#!/usr/bin/env python3
"""Confirm a BIN image holds little-endian audio.

Takes a WAV ripped independently (cdparanoia) and searches the image for those
exact bytes.  Searching rather than comparing at a fixed offset means drive
read-offset differences between the two extractors don't matter -- the needle
just turns up a few samples off.  If the needle is only found byte-swapped,
the image is big-endian and every player will render it as static.
"""
import sys


def wav_payload(path):
    with open(path, "rb") as fh:
        buf = fh.read()
    if buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
        raise SystemExit(f"{path}: not a RIFF/WAVE file")
    pos = 12
    while pos + 8 <= len(buf):
        cid = buf[pos:pos + 4]
        size = int.from_bytes(buf[pos + 4:pos + 8], "little")
        body = pos + 8
        if cid == b"data":
            return buf[body:body + size]
        pos = body + size + (size & 1)
    raise SystemExit(f"{path}: no data chunk")


def pick_needle(pcm, size=1 << 16):
    """First window that isn't near-silent -- silence matches everywhere."""
    for start in range(0, max(len(pcm) - size, 1), size):
        window = pcm[start:start + size]
        if len(window) < size:
            break
        if sum(window[::997]) > 8 * len(window[::997]):
            return window
    return pcm[:size]


def swab(data):
    out = bytearray(data)
    out[0::2], out[1::2] = data[1::2], data[0::2]
    return bytes(out)


def main():
    wav, binpath = sys.argv[1], sys.argv[2]
    needle = pick_needle(wav_payload(wav))
    if len(needle) < 4096:
        raise SystemExit("reference rip too short to verify")

    with open(binpath, "rb") as fh:
        image = fh.read()

    at = image.find(needle)
    if at >= 0:
        print(f"   OK: little-endian confirmed (matched {len(needle)} bytes "
              f"at image offset {at}, sector {at // 2352})")
        return 0

    if image.find(swab(needle)) >= 0:
        print("   FAIL: image is BIG-endian -- it will play as static.")
        print("   Fix: dd if=img.bin of=fixed.bin conv=swab bs=2352")
        return 1

    print("   INCONCLUSIVE: reference bytes not found in either byte order.")
    print("   Usually means read errors on a damaged disc, or the drive")
    print("   returned different data on the two passes. Listen before trusting.")
    return 2


if __name__ == "__main__":
    sys.exit(main())

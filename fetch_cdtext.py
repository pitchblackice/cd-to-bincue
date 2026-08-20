#!/usr/bin/env python3
"""If a disc has no CD-TEXT of its own, look it up on MusicBrainz and inject it.

Identification needs exact per-track frame offsets read straight off the
drive's TOC. That part is delegated to cd-discid --musicbrainz (a small,
single-purpose, well-tested tool -- `sudo apt install cd-discid`); this
script only adds the MusicBrainz disc-id hash (SHA1 of the offsets, base64
with '.', '_', '-' in place of '+', '/', '=' -- see
https://musicbrainz.org/doc/Disc_ID_Calculation) and the web lookup, then
writes the result back into the .toc as CD_TEXT blocks in the same shape
cdrdao itself would have written had the disc carried them. apply_cdtext.py
later carries those into the .cue.

Never fatal: any failure (no cd-discid, no network, no match) just leaves
the .toc untouched and the rip proceeds without CD-TEXT.

With --print-name, also prints "<Performer> - <Title>" (from the disc's own
CD-TEXT, or the block just fetched from MusicBrainz) to stdout, for a caller
that wants to name a file after the disc. --no-fetch skips the MusicBrainz
lookup entirely, so --print-name only succeeds if the disc carries CD-TEXT
itself.

Usage: fetch_cdtext.py [--print-name] [--no-fetch] <name>.toc <device>
"""
import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request

from toctext import escape_for_toc, parse_disc_text

MB_API = "https://musicbrainz.org/ws/2/discid/{}?fmt=json&inc=recordings+artist-credits+labels"
USER_AGENT = "cd2bincue/1.0 ( personal CD-ripping script, no public tracker )"


def mb_disc_id(last, offsets, leadout, first=1):
    frames = [leadout] + offsets + [0] * (99 - last)
    payload = f"{first:02X}{last:02X}" + "".join(f"{f:08X}" for f in frames)
    digest = hashlib.sha1(payload.encode("ascii")).digest()
    b64 = base64.b64encode(digest).decode("ascii")
    return b64.replace("+", ".").replace("/", "_").replace("=", "-")


def read_offsets(device):
    proc = subprocess.run(["cd-discid", "--musicbrainz", device], capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "cd-discid failed")
    nums = [int(x) for x in proc.stdout.split()]
    last = nums[0]
    offsets = nums[1:1 + last]
    leadout = nums[1 + last]
    return last, offsets, leadout


def artist_name(credit):
    if not credit:
        return None
    parts = []
    for c in credit:
        if isinstance(c, str):
            parts.append(c)
        else:
            parts.append(c.get("name", "") + c.get("joinphrase", ""))
    name = "".join(parts).strip()
    return name or None


def fetch_release(discid):
    req = urllib.request.Request(MB_API.format(discid), headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, []
        raise
    releases = data.get("releases") or ([data] if data.get("title") else [])
    return (releases[0] if releases else None), releases


def matching_medium(release, discid):
    media = release.get("media", [])
    for m in media:
        for d in m.get("discs", []):
            if d.get("id") == discid:
                return m
    return media[0] if media else {}


def cdtext_block(title=None, performer=None, disc_id=None, upc_ean=None):
    lang = []
    if title:
        lang.append(f'    TITLE "{escape_for_toc(title)}"')
    if performer:
        lang.append(f'    PERFORMER "{escape_for_toc(performer)}"')
    if disc_id:
        lang.append(f'    DISC_ID "{escape_for_toc(disc_id)}"')
    if upc_ean:
        lang.append(f'    UPC_EAN "{escape_for_toc(upc_ean)}"')
    if not lang:
        return []
    return ["CD_TEXT {", "  LANGUAGE 0 {", *lang, "  }", "}"]


def inject(toc_text, release, discid, tracks):
    title = release.get("title")
    performer = artist_name(release.get("artist-credit"))
    barcode = release.get("barcode") or None

    global_block = cdtext_block(title=title, performer=performer, disc_id=discid, upc_ean=barcode)
    if global_block:
        global_block = [
            f"// CD-TEXT below fetched from MusicBrainz release {release.get('id')}",
            f"// (disc id {discid}) -- not read from the disc itself",
            *global_block,
        ]

    # Global block goes right after CATALOG (or CD_DA if there's no CATALOG),
    # same spot cdrdao itself uses -- always before the first TRACK statement,
    # not spliced in between a "// Track N" comment and its TRACK line.
    if global_block:
        anchor = re.search(r'^\s*CATALOG\s+"[^"]*"', toc_text, re.M) or re.search(r"^\s*CD_DA\s*$", toc_text, re.M)
        insert_at = anchor.end() if anchor else 0
        toc_text = toc_text[:insert_at] + "\n\n" + "\n".join(global_block) + toc_text[insert_at:]

    lines = toc_text.splitlines()
    out = []
    track_idx = 0
    for line in lines:
        if re.match(r"^\s*TRACK\s+\S+", line):
            track_idx += 1
        if re.match(r'^\s*(FILE|AUDIOFILE)\s+"', line) and 0 < track_idx <= len(tracks):
            t = tracks[track_idx - 1]
            block = cdtext_block(title=t.get("title"), performer=artist_name(t.get("artist-credit")) or performer)
            out.extend(block)
        out.append(line)

    return "\n".join(out) + "\n"


def ensure_cdtext(toc_path, toc_text, device, no_fetch):
    """Make sure toc_text has disc-level CD-TEXT, fetching it from MusicBrainz if needed.

    Returns the (possibly updated) toc_text, and writes it back to toc_path if it changed.
    Never raises: any failure just leaves toc_text as it was.
    """
    if re.search(r"^\s*CD_TEXT\s*\{", toc_text, re.M):
        print(">> disc already has CD-TEXT, skipping MusicBrainz lookup", file=sys.stderr)
        return toc_text

    if no_fetch:
        print(">> --no-fetch set, skipping MusicBrainz lookup", file=sys.stderr)
        return toc_text

    try:
        last, offsets, leadout = read_offsets(device)
    except FileNotFoundError:
        print(">> cd-discid not installed (sudo apt install cd-discid); skipping CD-TEXT lookup", file=sys.stderr)
        return toc_text
    except (RuntimeError, subprocess.TimeoutExpired, ValueError, IndexError) as e:
        print(f">> could not read TOC offsets for disc lookup ({e}); skipping", file=sys.stderr)
        return toc_text

    discid = mb_disc_id(last, offsets, leadout)
    print(f">> looking up disc id {discid} on MusicBrainz", file=sys.stderr)

    try:
        release, alternatives = fetch_release(discid)
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        print(f">> MusicBrainz lookup failed ({e}); continuing without CD-TEXT", file=sys.stderr)
        return toc_text

    if not release:
        print(">> no MusicBrainz match for this disc; continuing without CD-TEXT", file=sys.stderr)
        return toc_text

    if len(alternatives) > 1:
        print(f">> {len(alternatives)} releases share this disc id, using the first:", file=sys.stderr)
        for r in alternatives:
            print(f"   - {r.get('id')}: {r.get('title')}", file=sys.stderr)

    medium = matching_medium(release, discid)
    tracks = medium.get("tracks", [])

    toc_text = inject(toc_text, release, discid, tracks)
    with open(toc_path, "w") as f:
        f.write(toc_text)

    print(f">> wrote CD-TEXT for \"{release.get('title')}\" -- {artist_name(release.get('artist-credit'))} "
          f"into {toc_path}", file=sys.stderr)
    return toc_text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("toc_path", metavar="<name>.toc")
    ap.add_argument("device")
    ap.add_argument("--print-name", action="store_true",
                     help='print "<Performer> - <Title>" from the disc CD-TEXT to stdout')
    ap.add_argument("--no-fetch", action="store_true",
                     help="don't query MusicBrainz; only use CD-TEXT already on the disc")
    args = ap.parse_args()

    with open(args.toc_path) as f:
        toc_text = f.read()

    toc_text = ensure_cdtext(args.toc_path, toc_text, args.device, args.no_fetch)

    if not args.print_name:
        return 0

    disc = parse_disc_text(toc_text)
    title, performer = disc.get("TITLE"), disc.get("PERFORMER")
    if not (title and performer):
        print(">> could not determine artist/album from CD-TEXT", file=sys.stderr)
        return 2

    print(f"{performer} - {title}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

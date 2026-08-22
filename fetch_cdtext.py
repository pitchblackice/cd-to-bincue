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

--artist/--album give MusicBrainz a hint when the exact disc id has no match
(a common case for discs MusicBrainz doesn't have this exact pressing's TOC
for). If the disc-id lookup comes up empty and either is given, a free-text
MusicBrainz search for that artist/album is tried as a fallback, and its top
hit is used instead.

--discid <id> skips computing the disc id from the drive/cue entirely and
looks that id up on MusicBrainz directly -- for when you've already found
the right disc (or the right alternate pressing) on musicbrainz.org and want
its CD-TEXT without relying on this disc's own offsets matching it.

--cover-art <path-without-extension> downloads the release's front cover
from the Cover Art Archive (https://coverartarchive.org) once a MusicBrainz
release has been identified -- via disc id, the --artist/--album fallback
search, or --discid -- and saves it to <path-without-extension>.<ext>, ext
taken from the response's Content-Type (usually .jpg). This runs even when
the disc already carries its own CD-TEXT (which otherwise short-circuits the
MusicBrainz lookup entirely), since cover art still needs a release id.
Never fatal: no release match, no art on the archive, or a network failure
all just skip it.

--update-cd-text <name>.cue looks up and grafts CD-TEXT onto an *existing*
cue after the fact, with no drive and no .toc involved. A single-FILE cue's
own TRACK/INDEX 01 layout plus its .bin's size is exactly the information
cd-discid would otherwise read off the drive, so that's used to compute the
same MusicBrainz disc id and the result is grafted straight into the .cue
(idempotent -- re-running it replaces rather than duplicates a prior graft).

Usage: fetch_cdtext.py [--print-name] [--no-fetch] [--artist NAME] [--album NAME] [--discid ID]
                       [--cover-art PATH] <name>.toc <device>
       fetch_cdtext.py --update-cd-text <name>.cue [--artist NAME] [--album NAME] [--discid ID]
                       [--cover-art PATH]
"""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

from apply_cdtext import merge_cdtext_into_cue
from toctext import escape_for_toc, parse_disc_text

MB_API = "https://musicbrainz.org/ws/2/discid/{}?fmt=json&inc=recordings+artist-credits+labels"
MB_RELEASE_API = "https://musicbrainz.org/ws/2/release/{}?fmt=json&inc=recordings+artist-credits+labels"
MB_SEARCH_API = "https://musicbrainz.org/ws/2/release/?query={}&fmt=json&limit=5"
COVER_ART_API = "https://coverartarchive.org/release/{}/front"
COVER_ART_EXT_BY_CONTENT_TYPE = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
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


FRAMES_PER_SECOND = 75
LEAD_IN_FRAMES = 150  # standard 2-second pregap before track 1 index 01 -- not stored in the .bin payload
SECTOR_BYTES = 2352


def frames_from_cue_timestamp(ts):
    mm, ss, ff = (int(x) for x in ts.split(":"))
    return (mm * 60 + ss) * FRAMES_PER_SECOND + ff


def read_offsets_from_cue(cue_path):
    """Derive MusicBrainz disc offsets from a cue's own TRACK/INDEX 01 layout and its .bin's size, in
    place of cd-discid reading them off the drive. A cue's INDEX 01 timestamps are frame positions
    within the .bin, which starts right where the disc's standard lead-in pregap ends -- so disc-frame
    offset = cue frame + LEAD_IN_FRAMES, same convention cd-discid's own numbers use.

    Returns (last_track, offsets, leadout, bin_path). Raises ValueError/OSError on anything that keeps
    this from being computed (not a single-FILE cue, missing INDEX 01, missing .bin).
    """
    with open(cue_path) as f:
        cue_text = f.read()

    file_matches = re.findall(r'^\s*FILE\s+"([^"]+)"\s+BINARY\s*$', cue_text, re.M)
    if len(file_matches) != 1:
        raise ValueError(f"expected exactly one FILE ... BINARY line in {cue_path}, found {len(file_matches)}")
    bin_path = os.path.join(os.path.dirname(cue_path), file_matches[0])

    track_starts = [m.start() for m in re.finditer(r"^\s*TRACK\s+\d+\s+AUDIO\s*$", cue_text, re.M)]
    if not track_starts:
        raise ValueError(f"no TRACK ... AUDIO entries found in {cue_path}")
    track_starts.append(len(cue_text))

    offsets = []
    for i in range(len(track_starts) - 1):
        seg = cue_text[track_starts[i]:track_starts[i + 1]]
        idx01 = re.search(r"^\s*INDEX\s+01\s+(\d+:\d+:\d+)", seg, re.M)
        if not idx01:
            raise ValueError(f"a TRACK in {cue_path} has no INDEX 01")
        offsets.append(frames_from_cue_timestamp(idx01.group(1)) + LEAD_IN_FRAMES)

    total_frames = os.path.getsize(bin_path) // SECTOR_BYTES
    leadout = total_frames + LEAD_IN_FRAMES

    return len(offsets), offsets, leadout, bin_path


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


def fetch_release_by_id(release_id):
    req = urllib.request.Request(MB_RELEASE_API.format(release_id), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)


def search_release(artist, album):
    """Fall back to a free-text MusicBrainz search using an artist/album hint, for when the exact
    disc id has no match (e.g. MusicBrainz doesn't know this particular pressing's TOC). Returns
    (release, alternatives) shaped like fetch_release's, or (None, []) if nothing came back or
    neither hint was given. Raises the same network/parse errors fetch_release does.
    """
    if not (artist or album):
        return None, []
    parts = []
    if artist:
        parts.append(f'artist:"{artist}"')
    if album:
        parts.append(f'release:"{album}"')
    query = urllib.parse.quote(" AND ".join(parts))
    req = urllib.request.Request(MB_SEARCH_API.format(query), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.load(resp)
    hits = data.get("releases") or []
    if not hits:
        return None, []
    return fetch_release_by_id(hits[0]["id"]), hits


def fetch_cover_art(release_id, dest_base):
    """Download the release's front cover from the Cover Art Archive to dest_base + an extension
    taken from the response's Content-Type. Returns the path written, or None if the release has
    no front cover there or the fetch fails. Never raises.
    """
    req = urllib.request.Request(COVER_ART_API.format(release_id), headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
            content_type = resp.headers.get("Content-Type", "").split(";")[0].strip()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(">> no cover art on the Cover Art Archive for this release", file=sys.stderr)
        else:
            print(f">> cover art fetch failed ({e})", file=sys.stderr)
        return None
    except (urllib.error.URLError, OSError) as e:
        print(f">> cover art fetch failed ({e})", file=sys.stderr)
        return None

    dest_path = dest_base + COVER_ART_EXT_BY_CONTENT_TYPE.get(content_type, ".jpg")
    with open(dest_path, "wb") as f:
        f.write(data)
    print(f">> saved cover art to {dest_path}", file=sys.stderr)
    return dest_path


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


def ensure_cdtext(toc_path, toc_text, device, no_fetch, artist=None, album=None, discid=None, cover_art=None):
    """Make sure toc_text has disc-level CD-TEXT, fetching it from MusicBrainz if needed.

    artist/album, if given, are tried as a free-text search fallback when the exact disc id has
    no match. discid, if given, is used as-is instead of being computed from the drive's TOC.
    cover_art, if given, is a path (no extension) to save the release's front cover to -- this
    still runs even when the disc already has its own CD-TEXT, since that alone doesn't need a
    MusicBrainz lookup but cover art does.

    Returns the (possibly updated) toc_text, and writes it back to toc_path if it changed.
    Never raises: any failure just leaves toc_text as it was.
    """
    has_cdtext = bool(re.search(r"^\s*CD_TEXT\s*\{", toc_text, re.M))
    if has_cdtext and not cover_art:
        print(">> disc already has CD-TEXT, skipping MusicBrainz lookup", file=sys.stderr)
        return toc_text

    if no_fetch:
        print(">> --no-fetch set, skipping MusicBrainz lookup", file=sys.stderr)
        return toc_text

    if discid:
        print(f">> using given disc id {discid} on MusicBrainz", file=sys.stderr)
    else:
        try:
            last, offsets, leadout = read_offsets(device)
        except FileNotFoundError:
            print(">> cd-discid not installed (sudo apt install cd-discid); skipping CD-TEXT lookup",
                  file=sys.stderr)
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

    if not release and (artist or album):
        print(f">> disc id {discid} had no MusicBrainz match; trying artist/album search "
              f"({artist or '?'} / {album or '?'})", file=sys.stderr)
        try:
            release, alternatives = search_release(artist, album)
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
            print(f">> MusicBrainz search failed ({e}); continuing without CD-TEXT", file=sys.stderr)
            return toc_text

    if not release:
        print(">> no MusicBrainz match for this disc; continuing without CD-TEXT", file=sys.stderr)
        return toc_text

    if len(alternatives) > 1:
        print(f">> {len(alternatives)} releases share this disc id, using the first:", file=sys.stderr)
        for r in alternatives:
            print(f"   - {r.get('id')}: {r.get('title')}", file=sys.stderr)

    if cover_art:
        fetch_cover_art(release.get("id"), cover_art)

    if has_cdtext:
        return toc_text

    medium = matching_medium(release, discid)
    tracks = medium.get("tracks", [])

    toc_text = inject(toc_text, release, discid, tracks)
    with open(toc_path, "w") as f:
        f.write(toc_text)

    print(f">> wrote CD-TEXT for \"{release.get('title')}\" -- {artist_name(release.get('artist-credit'))} "
          f"into {toc_path}", file=sys.stderr)
    return toc_text


def update_cue_cd_text(cue_path, artist=None, album=None, discid=None, cover_art=None):
    """Look up CD-TEXT on MusicBrainz using cue_path's own track layout to identify the disc, and graft
    it into cue_path in place -- no drive, no .toc. artist/album, if given, are tried as a free-text
    search fallback when the exact disc id has no match. discid, if given, is used as-is instead of
    being derived from the cue's own layout. cover_art, if given, is a path (no extension) to save the
    release's front cover to. Never raises: any failure just leaves the cue untouched and this returns
    a non-zero status for the caller to notice.
    """
    if discid:
        print(f">> using given disc id {discid} on MusicBrainz", file=sys.stderr)
    else:
        try:
            last, offsets, leadout, bin_path = read_offsets_from_cue(cue_path)
        except (ValueError, OSError) as e:
            print(f">> could not derive disc offsets from {cue_path} ({e})", file=sys.stderr)
            return 1

        discid = mb_disc_id(last, offsets, leadout)
        print(f">> looking up disc id {discid} on MusicBrainz (from {os.path.basename(bin_path)}'s layout)",
              file=sys.stderr)

    try:
        release, alternatives = fetch_release(discid)
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        print(f">> MusicBrainz lookup failed ({e}); cue left unchanged", file=sys.stderr)
        return 1

    if not release and (artist or album):
        print(f">> disc id {discid} had no MusicBrainz match; trying artist/album search "
              f"({artist or '?'} / {album or '?'})", file=sys.stderr)
        try:
            release, alternatives = search_release(artist, album)
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
            print(f">> MusicBrainz search failed ({e}); cue left unchanged", file=sys.stderr)
            return 1

    if not release:
        print(">> no MusicBrainz match for this disc; cue left unchanged", file=sys.stderr)
        return 1

    if len(alternatives) > 1:
        print(f">> {len(alternatives)} releases share this disc id, using the first:", file=sys.stderr)
        for r in alternatives:
            print(f"   - {r.get('id')}: {r.get('title')}", file=sys.stderr)

    if cover_art:
        fetch_cover_art(release.get("id"), cover_art)

    medium = matching_medium(release, discid)
    performer = artist_name(release.get("artist-credit"))
    disc = {
        "TITLE": release.get("title"),
        "PERFORMER": performer,
        "DISC_ID": discid,
        "UPC_EAN": release.get("barcode") or None,
    }
    tracks = [
        {"TITLE": t.get("title"), "PERFORMER": artist_name(t.get("artist-credit")) or performer}
        for t in medium.get("tracks", [])
    ]

    with open(cue_path) as f:
        cue_text = f.read()

    # catalog=None: MusicBrainz's barcode is the UPC/EAN CD-TEXT field, not a disc CATALOG number --
    # same split fetch_cdtext.py's toc-based path makes (that one goes through cdtext_block/inject
    # instead, but the distinction is identical).
    with open(cue_path, "w") as f:
        f.write(merge_cdtext_into_cue(cue_text, None, disc, tracks))

    print(f">> wrote CD-TEXT for \"{release.get('title')}\" -- {performer} into {cue_path}", file=sys.stderr)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("toc_path", metavar="<name>.toc", nargs="?")
    ap.add_argument("device", nargs="?")
    ap.add_argument("--print-name", action="store_true",
                     help='print "<Performer> - <Title>" from the disc CD-TEXT to stdout')
    ap.add_argument("--no-fetch", action="store_true",
                     help="don't query MusicBrainz; only use CD-TEXT already on the disc")
    ap.add_argument("--artist", help="artist name hint, used as a MusicBrainz search fallback if the "
                                      "disc id itself has no match")
    ap.add_argument("--album", help="album/release title hint, used as a MusicBrainz search fallback "
                                     "if the disc id itself has no match")
    ap.add_argument("--discid", help="use this MusicBrainz disc id directly instead of computing one "
                                      "from the drive/cue -- for a disc id found by hand on musicbrainz.org")
    ap.add_argument("--cover-art", metavar="PATH",
                     help="download the release's front cover from the Cover Art Archive to "
                          "PATH.<ext> (ext from the response's Content-Type) once a release is identified")
    ap.add_argument("--update-cd-text", metavar="<name>.cue",
                     help="graft MusicBrainz CD-TEXT onto an existing cue, identified from the cue's own "
                          "track layout -- no drive or .toc needed. Mutually exclusive with the other args.")
    args = ap.parse_args()

    if args.update_cd_text:
        return update_cue_cd_text(args.update_cd_text, artist=args.artist, album=args.album,
                                   discid=args.discid, cover_art=args.cover_art)

    if not args.toc_path or not args.device:
        ap.error("<name>.toc and <device> are required unless --update-cd-text is given")

    with open(args.toc_path) as f:
        toc_text = f.read()

    toc_text = ensure_cdtext(args.toc_path, toc_text, args.device, args.no_fetch,
                              artist=args.artist, album=args.album, discid=args.discid,
                              cover_art=args.cover_art)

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

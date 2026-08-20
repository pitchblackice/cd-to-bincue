#!/usr/bin/env python3
"""Graft CATALOG / ISRC / CD-TEXT from a cdrdao .toc onto the .cue toc2cue made.

toc2cue only ever emits FILE/TRACK/INDEX lines -- it silently drops CATALOG,
ISRC, and every CD-TEXT field, even though cdrdao read-cd already captured
them (or fetch_cdtext.py synthesized them) in the .toc. This fills that gap
by parsing the .toc and rewriting the .cue in place with the fields cue
sheets natively support (CATALOG, TITLE, PERFORMER, SONGWRITER, ISRC) plus
REM lines for the rest (COMPOSER, ARRANGER, MESSAGE, DISC_ID, GENRE,
UPC_EAN), which have no native cue keyword.

Usage: apply_cdtext.py <name>.toc <name>.cue
"""
import re
import sys

from toctext import TRACK_FIELDS, extract_items, find_block, first_language_block, parse_disc_text, sanitize_for_cue

REM_ONLY = ["COMPOSER", "ARRANGER", "MESSAGE", "DISC_ID", "GENRE", "UPC_EAN"]


def parse_toc(text):
    first_track = re.search(r"^\s*TRACK\s+\S+", text, re.M)
    global_text = text[:first_track.start()] if first_track else text

    catalog = None
    m = re.search(r'^\s*CATALOG\s+"([^"]*)"', global_text, re.M)
    if m:
        catalog = re.sub(r"\s+", "", m.group(1))

    disc = parse_disc_text(text)

    track_starts = [m.start() for m in re.finditer(r"^\s*TRACK\s+\S+", text, re.M)]
    track_starts.append(len(text))
    tracks = []
    for i in range(len(track_starts) - 1):
        seg = text[track_starts[i]:track_starts[i + 1]]
        cdtext_start = seg.find("CD_TEXT")
        isrc_search_space = seg if cdtext_start == -1 else seg[:cdtext_start]
        isrc = None
        m = re.search(r'^\s*ISRC\s+"([^"]*)"', isrc_search_space, re.M)
        if m:
            isrc = re.sub(r"\s+", "", m.group(1))
        fields = {}
        if cdtext_start != -1:
            cdtext_block, _ = find_block(seg, "CD_TEXT", cdtext_start)
            if cdtext_block:
                lang = first_language_block(cdtext_block)
                if lang:
                    fields = extract_items(lang, TRACK_FIELDS)
        tracks.append({"isrc": isrc, **fields})

    return catalog, disc, tracks


def disc_lines(catalog, disc):
    lines = []
    if catalog:
        lines.append(f"CATALOG {catalog}")
    for field in ("TITLE", "PERFORMER", "SONGWRITER"):
        if disc.get(field):
            lines.append(f'{field} "{sanitize_for_cue(disc[field])}"')
    for field in REM_ONLY:
        if disc.get(field):
            lines.append(f'REM {field} "{sanitize_for_cue(disc[field])}"')
    return lines


def track_lines(track):
    lines = []
    for field in ("TITLE", "PERFORMER", "SONGWRITER"):
        if track.get(field):
            lines.append(f'    {field} "{sanitize_for_cue(track[field])}"')
    if track.get("isrc"):
        lines.append(f"    ISRC {track['isrc']}")
    for field in REM_ONLY:
        if track.get(field):
            lines.append(f'    REM {field} "{sanitize_for_cue(track[field])}"')
    return lines


# Lines this module itself writes into a cue (disc- and track-level). Stripped before re-inserting
# fresh ones so grafting is idempotent -- safe to re-run against a cue that already has CD-TEXT on it,
# which fetch_cdtext.py's --update-cd-text needs since "update" implies overwriting a prior graft.
CUE_META_RE = re.compile(r'^\s*(CATALOG\b|TITLE\s|PERFORMER\s|SONGWRITER\s|ISRC\s|'
                          r'REM\s+(?:COMPOSER|ARRANGER|MESSAGE|DISC_ID|GENRE|UPC_EAN)\s)')


def merge_cdtext_into_cue(cue_text, catalog, disc, tracks):
    """Strip any previously-grafted CD-TEXT lines out of cue_text, then insert fresh ones from
    catalog/disc/tracks. Returns the new cue text; does not touch disk."""
    cue_lines = [line for line in cue_text.splitlines() if not CUE_META_RE.match(line)]

    out = disc_lines(catalog, disc)
    track_idx = 0
    for line in cue_lines:
        out.append(line)
        if re.match(r"^\s*TRACK\s+\d+\s+AUDIO", line):
            if track_idx < len(tracks):
                out.extend(track_lines(tracks[track_idx]))
            track_idx += 1

    return "\n".join(out) + "\n"


def main():
    if len(sys.argv) != 3:
        print("usage: apply_cdtext.py <name>.toc <name>.cue", file=sys.stderr)
        return 2
    toc_path, cue_path = sys.argv[1], sys.argv[2]

    with open(toc_path) as f:
        toc_text = f.read()
    catalog, disc, tracks = parse_toc(toc_text)

    if not catalog and not disc and not any(t.get("isrc") or len(t) > 1 for t in tracks):
        print(">> no CATALOG/ISRC/CD-TEXT found in the toc-file, cue left as-is")
        return 0

    with open(cue_path) as f:
        cue_text = f.read()

    with open(cue_path, "w") as f:
        f.write(merge_cdtext_into_cue(cue_text, catalog, disc, tracks))

    have = [k for k in ("TITLE", "PERFORMER") if disc.get(k)]
    print(f">> wrote CD-TEXT to {cue_path}" + (f" ({', '.join(have)})" if have else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())

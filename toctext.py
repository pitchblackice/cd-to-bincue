"""Shared CD-TEXT helpers for cdrdao .toc files.

cdrdao's own read-cd captures a disc's real CD-TEXT (if any) straight into
the .toc file as CD_TEXT { LANGUAGE_MAP {...} LANGUAGE n {...} } blocks --
see cdrdao(1). toc2cue does not carry any of that (nor CATALOG, nor ISRC)
into the .cue it writes; apply_cdtext.py reads it back out of the .toc and
grafts it onto the .cue. fetch_cdtext.py writes synthetic blocks in the same
shape when the disc itself has none.

Field reference (cdrdao(1), "CD-TEXT Blocks"): TITLE, PERFORMER, SONGWRITER,
COMPOSER, ARRANGER, MESSAGE, DISC_ID, GENRE, UPC_EAN are string items;
DISC_ID/GENRE/UPC_EAN are disc-only. GENRE's on-disc encoding mixes a binary
genre code with a string and its toc-file syntax isn't reliably documented,
so it's read (best effort) but never written here.
"""
import re

TRACK_FIELDS = ["TITLE", "PERFORMER", "SONGWRITER", "COMPOSER", "ARRANGER", "MESSAGE"]
DISC_FIELDS = TRACK_FIELDS + ["DISC_ID", "UPC_EAN", "GENRE"]


def scan_block(text, open_pos):
    """Given the index of a '{', return (inner_text, index_after_matching_close) or (None, open_pos)."""
    depth = 0
    in_str = False
    i = open_pos
    while i < len(text):
        c = text[i]
        if in_str:
            if c == "\\":
                i += 1
            elif c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return text[open_pos + 1:i], i + 1
        i += 1
    return None, open_pos


def find_block(text, key, start=0):
    """Find the first top-level `key {`; return (inner_text, index_after_close) or (None, start)."""
    m = re.search(rf"\b{re.escape(key)}\s*\{{", text[start:])
    if not m:
        return None, start
    inner, end = scan_block(text, start + m.end() - 1)
    return inner, (end if inner is not None else start)


def first_language_block(container_text):
    """First `LANGUAGE <n> { ... }` in a CD_TEXT block (LANGUAGE_MAP never matches: no space before '{MAP')."""
    m = re.search(r"\bLANGUAGE\s+\d+\s*\{", container_text)
    if not m:
        return None
    inner, _ = scan_block(container_text, m.end() - 1)
    return inner


def unescape_toc(s):
    return s.replace('\\"', '"').replace("\\\\", "\\")


def parse_disc_text(toc_text):
    """Extract the disc-level CD-TEXT fields (TITLE, PERFORMER, ...) from a toc-file's global CD_TEXT block, if any."""
    first_track = re.search(r"^\s*TRACK\s+\S+", toc_text, re.M)
    global_text = toc_text[:first_track.start()] if first_track else toc_text
    block, _ = find_block(global_text, "CD_TEXT")
    if not block:
        return {}
    lang = first_language_block(block)
    if not lang:
        return {}
    return extract_items(lang, DISC_FIELDS)


def extract_items(block_text, fields):
    out = {}
    for field in fields:
        if field == "GENRE":
            m = re.search(r"GENRE[^\"{}]*\"([^\"]*)\"", block_text, re.S)
        else:
            m = re.search(rf'\b{field}\s*"((?:[^"\\]|\\.)*)"', block_text)
        if m:
            val = unescape_toc(m.group(1)).strip()
            if val:
                out[field] = val
    return out


def escape_for_toc(s):
    s = re.sub(r"[\x00-\x1f]", " ", s).strip()
    return s.replace("\\", "\\\\").replace('"', '\\"')[:250]


def sanitize_for_cue(s):
    s = re.sub(r"[\x00-\x1f]", " ", s).strip()
    return s.replace('"', "'")[:250]

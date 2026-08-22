# cd-to-bincue

Rip an audio CD to a BIN/CUE image that actually plays correctly in normal
players -- with CD-TEXT preserved (or fetched from MusicBrainz when the disc
doesn't carry any).

    ./cd2bincue.sh                    # auto-names from CD-TEXT / MusicBrainz
    ./cd2bincue.sh "Artist - Album"   # or name it yourself
    ./cd2bincue.sh --artist Metallica --album "Master of Puppets"   # hint MusicBrainz when the disc id alone has no match
    ./cd2bincue.sh --update-cd-text "Artist - Album.cue"   # fetch/refresh CD-TEXT (and cover art) on an existing cue, no drive needed

## Requirements

- [`cdrdao`](https://cdrdao.sourceforge.net/) -- the actual disc reader
- [`cdparanoia`](https://www.xiph.org/paranoia/) -- used as an independent
  second reader for byte-order verification
- [`cd-discid`](https://github.com/rocky/libcdio-paranoia) -- reads exact
  per-track frame offsets for the MusicBrainz disc-id lookup
  (`sudo apt install cdrdao cdparanoia cd-discid`)
- Python 3, stdlib only

## Files

| File | Purpose |
| --- | --- |
| `cd2bincue.sh` | Entry point: read -> convert -> byte-swap -> verify |
| `fetch_cdtext.py` | Looks up MusicBrainz and writes CD-TEXT into the `.toc` when the disc has none of its own |
| `apply_cdtext.py` | Grafts CATALOG/ISRC/CD-TEXT from the `.toc` onto the `.cue` (which `toc2cue` drops) |
| `toctext.py` | Shared CD-TEXT parsing helpers for the two scripts above |
| `verify_byteorder.py` | Confirms the final image is little-endian by searching for bytes from an independent `cdparanoia` read |

Output per rip lands in `./<basename>/`: `<basename>.bin`, `<basename>.cue`,
and, when a MusicBrainz release is identified and the [Cover Art
Archive](https://coverartarchive.org) has a front cover for it, `cover.jpg`
(or whatever extension the archive serves it as). A `<basename>.toc` is
used along the way but deleted once the cue is built, since the cue is the
lossless-enough record from that point on. These are rip-specific and are
gitignored -- see below.

## Why not just cdrdao + toc2cue

That is the right pair of tools, but the naive pipeline produces an image
that plays as full-scale static. `cdrdao` stores raw audio big-endian:

> Raw files must have the layout 'MSBLeft LSBLeft MSBRight LSBRight ...'
> (big endian byte order).  -- cdrdao(1)

Every BIN/CUE reader assumes little-endian (the same byte order as WAV
payload). `toc2cue` knows and says so, but doesn't fix it:

> if the toc-file contains audio tracks the byte order of the image file will
> be wrong. This will result in static noise  -- toc2cue(1)

So the pipeline is: read -> convert TOC -> **byte-swap the image** -> repoint
the cue at the swapped file.

## Why not just cdparanoia

`cdparanoia` extracts audio at least as well (`cdrdao` uses the same paranoia
code, mode 3 by default), but it only sees the track list. It cannot give you
pregap lengths, INDEX marks beyond 01, ISRC, or CD-TEXT, so a cue built from
its output silently flattens the disc structure. `cdrdao read-cd` writes a
toc-file with all of it, and `toc2cue` carries the gaps and indexes across.

Here `cdparanoia` is used only as an *independent* second reader for
verification.

## Deliberate choices

- **No `--read-subchan`.** It interleaves subchannel data into the image
  (2448-byte sectors). Needed for CD+G, but no ordinary BIN/CUE player
  understands it, and it will read as corrupt audio.
- **`--read-raw`.** No-op for pure audio; makes a data track on a mixed-mode
  or enhanced CD come out as 2352-byte MODE1_RAW, which is what BIN/CUE wants.
- **`dd conv=swab`** rather than ffmpeg/sox for the swap: it is a pure byte
  permutation, bit-exact and reversible, with no chance of a resample or
  dither being introduced. Sector size 2352 is even, so no sample straddles a
  block boundary.
- **Verification searches instead of compares.** The two extractors may apply
  different drive read offsets, so a fixed-offset `cmp` would fail on a good
  image. Searching for the reference bytes anywhere in the image tolerates
  that; finding them at all is what proves the byte order.

## Interpreting the verify step

- `OK` -- reference bytes found verbatim; byte order is right.
- `FAIL` -- found only byte-swapped; the swap step was skipped or done twice.
- `INCONCLUSIVE` -- neither. Normally a damaged disc where the two passes
  disagreed. Listen to the image before trusting it.

## Player compatibility notes

`.bin` + `.cue` with `FILE "x.bin" BINARY` is handled by foobar2000, Kodi,
mpv/ffmpeg-based players, and burning tools (ImgBurn, cdrdao itself). VLC's
cue support is weak and version-dependent; if a player rejects the image,
convert the container rather than re-ripping:

    # single-file FLAC + cue (same cue sheet works, edit FILE line)
    ffmpeg -f s16le -ar 44100 -ac 2 -i album.bin -c:a flac album.flac

    # or split to per-track WAVs using the cue
    cuebreakpoints album.cue | shnsplit -o wav album.bin

## CD-TEXT

`cdrdao read-cd` already pulls whatever CD-TEXT a disc's lead-in carries into
the `.toc` -- CATALOG, per-track ISRC, and (if present) `CD_TEXT { ... }`
blocks with TITLE/PERFORMER/SONGWRITER/COMPOSER/ARRANGER/MESSAGE, plus
DISC_ID/GENRE/UPC_EAN at the disc level. But `toc2cue` only ever emits
`FILE`/`TRACK`/`INDEX` lines -- it silently drops all of that, even CATALOG
and ISRC. `apply_cdtext.py` parses it back out of the `.toc` and grafts it
onto the `.cue`: CATALOG/TITLE/PERFORMER/SONGWRITER/ISRC as native cue
keywords, everything else (COMPOSER, ARRANGER, MESSAGE, DISC_ID, GENRE,
UPC_EAN) as `REM FIELD "value"` since cue sheets have no native keyword for
them. GENRE is read this way if present but never written by this project's
own scripts -- cdrdao's toc-file syntax for it mixes a binary genre code
with a string and isn't reliably documented, so round-tripping it from a
real disc is fine but synthesizing it isn't worth the risk of a malformed
toc-file.

Most discs, even commercial ones, don't actually carry CD-TEXT. When
`fetch_cdtext.py` finds no `CD_TEXT` block in the `.toc`, it identifies the
disc via MusicBrainz and writes one in, in the same shape cdrdao itself
would have -- so it flows through `apply_cdtext.py` unchanged either way.
Identification needs the disc's exact per-track frame offsets, which come
from `cd-discid --musicbrainz` (a direct TOC read off the drive via ioctl --
`sudo apt install cd-discid`); this project only adds the MusicBrainz
disc-id hash on top (SHA1 of the offsets, formatted per
https://musicbrainz.org/doc/Disc_ID_Calculation, base64 with `.`/`_`/`-` in
place of `+`/`/`/`=`) and the `GET /ws/2/discid/<id>` lookup. The hash
implementation is checked against libdiscid's own published test vector
(`test/test_put.c`) rather than trusted from memory.

Set `NO_LOOKUP=1` to skip the MusicBrainz step entirely (offline rips, or
just don't want to phone home). Either way it's non-fatal: no `cd-discid`,
no network, or no match all just leave the `.toc` without CD-TEXT and the
rip proceeds.

### When the disc id alone doesn't find a match

The exact disc-id lookup only matches a release if MusicBrainz has an entry
for *this pressing's* TOC specifically -- common gaps even for well-known
albums. Two flags help:

- `--artist NAME` / `--album NAME` -- hints tried as a free-text MusicBrainz
  search (`GET /ws/2/release?query=...`) whenever the disc-id lookup comes up
  empty. Its top hit is used in place of the missing disc-id match, for
  CD-TEXT and cover art alike.
- `--discid ID` -- skips computing the disc id altogether and looks that id
  up directly, for when you've already found the right disc (or the right
  alternate pressing) on musicbrainz.org by hand.

Both work in every mode -- the normal rip, `--update-cd-text`, and the
CD-TEXT-only quick-read used to auto-name a rip.

## Cover art

Once a MusicBrainz release is identified -- whether from the disc id, the
`--artist`/`--album` search fallback, or `--discid` -- its front cover is
fetched from the [Cover Art Archive](https://coverartarchive.org) and saved
as `cover.<ext>` (`.jpg`, `.png`, etc., taken from what the archive actually
serves) inside the rip's output folder. This runs even when the disc already
carries its own CD-TEXT, since text alone doesn't need a MusicBrainz lookup
but cover art does. `NO_LOOKUP=1` also skips this, and it's otherwise
non-fatal the same way CD-TEXT is: no match or no art there just means no
`cover.<ext>`.

### Updating CD-TEXT on an existing rip

    ./cd2bincue.sh --update-cd-text "Artist - Album.cue"

For a `.cue` you already have (from this tool or otherwise) that has no
CD-TEXT, or has stale CD-TEXT you want to refresh. This does **not** rip
anything -- it updates only that `.cue` and returns. It never touches the
drive: a single-`FILE` cue's own `TRACK`/`INDEX 01` positions plus its
`.bin`'s size are exactly the per-track frame offsets `cd-discid` would
otherwise read off the drive (each cue frame position plus the standard
150-frame lead-in pregap), so the same MusicBrainz disc-id hash and lookup
run against those instead. On a match, the fetched CD-TEXT is grafted
straight into the `.cue` (via the same `merge_cdtext_into_cue` used by
`apply_cdtext.py`), replacing rather than duplicating anything an earlier
graft left there -- safe to re-run. The same match is also used to fetch
cover art (see above) into `cover.<ext>` alongside the `.cue`. No match, no
`.bin` alongside the `.cue`, or a network failure all just leave the `.cue`
(and any existing cover art) unchanged.

This mode ignores `DEV`/`NO_LOOKUP`/`SKIP_VERIFY` -- it neither touches the
drive nor does any verification.

With no basename given on the command line, `cd2bincue.sh` does a quick
TOC-only read first (fast -- seconds, not minutes) purely to derive
`"<Artist> - <Album>"` from CD-TEXT/MusicBrainz before committing to the
full rip. If neither source can identify the disc, it stops and asks you to
supply a basename explicitly.

## Environment variables

- `DEV` -- optical device (default `/dev/cdrom`)
- `SKIP_VERIFY=1` -- skip the byte-order verification re-read
- `NO_LOOKUP=1` -- don't query MusicBrainz when the disc has no CD-TEXT

## Verifying the rip itself (not just byte order)

This workflow does not check the extraction against a database. For
provenance on a valuable disc, rip a second time and `cmp` the two images, or
use a ripper with AccurateRip support (`whipper`, not installed here) and
build the BIN/CUE from its output.

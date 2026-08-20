#!/usr/bin/env bash
# Rip an audio CD to a BIN/CUE image that plays correctly in normal players.
#
# Usage:  ./cd2bincue.sh [basename]
#         ./cd2bincue.sh --update-cd-text <name>.cue
#   env:  DEV=/dev/cdrom   optical device
#         SKIP_VERIFY=1    don't do the byte-order verification re-read
#         NO_LOOKUP=1      don't query MusicBrainz when the disc has no CD-TEXT
#
# With no basename, one is derived from the disc's own CD-TEXT (or, failing
# that, a MusicBrainz lookup) as "<Artist> - <Album>".
#
# Produces <basename>.bin (little-endian raw 2352-byte sectors) and
# <basename>.cue.  Keeps <basename>.toc as the lossless record of the TOC.
#
# CD-TEXT: cdrdao read-cd already pulls any CD-TEXT the disc itself carries
# into the .toc, but toc2cue drops CATALOG/ISRC/CD-TEXT entirely when
# converting to .cue. apply_cdtext.py grafts it back on. If the disc has none,
# fetch_cdtext.py looks it up on MusicBrainz (via cd-discid for the TOC-based
# disc id -- `sudo apt install cd-discid`) and writes it into the .toc first,
# in the same shape, so it flows through the same code path either way.
#
# --update-cd-text <name>.cue does NOT rip anything -- it returns immediately
# after updating just that .cue in place. It looks up CD-TEXT on MusicBrainz,
# identifying the disc from the cue's own TRACK/INDEX layout and its .bin's
# size, with no drive access at all.
set -euo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

if [[ ${1:-} == --update-cd-text ]]; then
    cue=${2:-}
    if [[ -z $cue ]]; then
        echo "usage: $0 --update-cd-text <name>.cue" >&2
        exit 2
    fi
    exec python3 "$here/fetch_cdtext.py" --update-cd-text "$cue"
fi

DEV=${DEV:-/dev/cdrom}
name=${1:-}

# 0. No basename given: do a quick TOC-only read (--fast-toc skips pregaps/
#    index marks, so this is seconds not minutes) purely to learn the disc's
#    CD-TEXT, then derive "<Artist> - <Album>" from it before committing to
#    a full rip. --no-fetch keeps this offline when NO_LOOKUP=1, same as the
#    real CD-TEXT step below; a local disc TOC read isn't a network lookup.
auto_named=0
if [[ -z $name ]]; then
    auto_named=1
    echo ">> no basename given -- reading disc TOC to look up CD-TEXT"
    name_tmpdir=$(mktemp -d -t cd2bincue-name.XXXXXX)
    trap 'rm -rf "$name_tmpdir"' EXIT
    name_toc="$name_tmpdir/name.toc"
    if ! cdrdao read-toc --device "$DEV" --fast-toc "$name_toc" >&2; then
        echo "could not read the disc's TOC to derive a name; supply one: $0 <basename>" >&2
        exit 2
    fi
    lookup_args=(--print-name)
    [[ ${NO_LOOKUP:-0} == 1 ]] && lookup_args+=(--no-fetch)
    name=$(python3 "$here/fetch_cdtext.py" "${lookup_args[@]}" "$name_toc" "$DEV") || name=""
    rm -rf "$name_tmpdir"
    trap - EXIT
    if [[ -z $name ]]; then
        echo "could not determine artist/album from CD-TEXT; supply a basename: $0 <basename>" >&2
        exit 2
    fi
    name=${name//\//-}
    echo ">> using \"$name\" from CD-TEXT"
fi

for f in "$name.bin" "$name.cue" "$name.toc" "$name.msb.bin"; do
    if [[ -e $f ]]; then
        if [[ $auto_named == 1 ]]; then
            reply=""
            read -r -p "\"$f\" already exists -- overwrite the \"$name\" rip? [y/N] " reply || reply=""
            case "$reply" in
                [yY]|[yY][eE][sS]) rm -f "$name.bin" "$name.cue" "$name.toc" "$name.msb.bin"; break ;;
                *) echo "aborting" >&2; exit 1 ;;
            esac
        else
            echo "refusing to overwrite existing $f" >&2
            exit 1
        fi
    fi
done

# 1. Full-disc read.  cdrdao defaults to --paranoia-mode 3 (scratch detection
#    and repair) for audio, and writes a toc-file with the gaps/indexes that a
#    plain per-track rip would throw away.
#
#    --read-raw makes any data track come out as 2352-byte MODE1_RAW sectors,
#    which is what BIN/CUE wants for mixed-mode discs; it is a no-op for pure
#    audio.  Deliberately NOT using --read-subchan: that interleaves subchannel
#    data into the image (2448-byte sectors) and no BIN/CUE player groks that.
echo ">> reading $DEV"
cdrdao read-cd \
    --device "$DEV" \
    --read-raw \
    --paranoia-mode 3 \
    --datafile "$name.msb.bin" \
    "$name.toc"

# 1b. No CD-TEXT on the disc itself?  Try to identify it via MusicBrainz and
#     write the same CD_TEXT blocks cdrdao would have, straight into the toc.
if [[ ${NO_LOOKUP:-0} != 1 ]]; then
    echo ">> checking for CD-TEXT"
    python3 "$here/fetch_cdtext.py" "$name.toc" "$DEV" || true
fi

# 2. TOC -> cue.
echo ">> converting toc to cue"
toc2cue "$name.toc" "$name.cue"

# 2b. toc2cue drops CATALOG/ISRC/CD-TEXT -- graft them back onto the cue.
python3 "$here/apply_cdtext.py" "$name.toc" "$name.cue" || echo ">> CD-TEXT graft failed, continuing with plain cue" >&2

# 3. The fix: cdrdao raw audio is 'MSBLeft LSBLeft MSBRight LSBRight' (big
#    endian).  BIN/CUE readers assume little endian, same as WAV payload.
#    Swap every 16-bit sample.  Sector size 2352 is even so no block straddles.
echo ">> byte-swapping to little endian"
dd if="$name.msb.bin" of="$name.bin" conv=swab bs=2352 status=none
rm -f "$name.msb.bin"

# 4. Point the cue at the swapped file (toc2cue named the pre-swap one).
sed -i -E "s|^FILE .*|FILE \"$(basename "$name").bin\" BINARY|" "$name.cue"

# 5. Prove the byte order is right by re-reading a slice with a second,
#    independent extractor and looking for those exact bytes in the image.
if [[ ${SKIP_VERIFY:-0} != 1 ]]; then
    echo ">> verifying byte order against an independent cdparanoia read"
    needle=$(mktemp -t needle.XXXXXX.wav)
    trap 'rm -f "$needle"' EXIT
    if ! cdparanoia -d "$DEV" -q -w "1[0:05.00]-1[0:13.00]" "$needle" 2>/dev/null; then
        echo "   (span read failed, falling back to full track 1)"
        cdparanoia -d "$DEV" -q -w 1 "$needle"
    fi
    if ! python3 "$here/verify_byteorder.py" "$needle" "$name.bin"; then
        echo ">> VERIFICATION DID NOT PASS -- see above before using this image" >&2
    fi
fi

echo
echo "done:"
ls -lh "$name.bin" "$name.cue" "$name.toc"

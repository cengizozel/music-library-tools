# music-library-tools

Personal scripts for managing and maintaining my FLAC music library.

The library is the single source of truth: new music lands in `_Staging/`, gets
quality-gated, identified against MusicBrainz, and filed into a fixed
`Artist/[Year] Album/` structure with clean tags - so tag-driven players
(Navidrome, Plex) and file-driven devices (Rockbox iPod, Neutron) all see the
same sane library. An MP3 mirror is derived from it for devices.

## One-time setup

First-timer? This is a Python project plus a few command-line media tools. Do
these four steps once on any machine (laptop or headless server) — see
[Running on a server](#running-on-a-server-headless) for server specifics.

**1. Clone and create the Python environment**

```bash
git clone https://github.com/cengizozel/music-library-tools
cd music-library-tools
python3 -m venv venv
venv/bin/pip install -r requirements.txt
```

**2. Install the system tools** (the pipeline shells out to these)

| Tool | Used for | If missing |
|---|---|---|
| `flac` | corruption test, encode | covers/validation skipped |
| `ffmpeg` | decode, MP3 convert, cover transcode | required |
| `cjpeg`, `jpegtran` | device-color-safe covers (Rockbox) | covers won't be device-optimized |
| `fpcalc` | acoustic fingerprinting (better matches) | matching still works, less robust |

```bash
# Ubuntu / Debian (e.g. the server):
sudo apt install -y flac ffmpeg libjpeg-turbo-progs libchromaprint-tools
# Arch:
sudo pacman -S flac ffmpeg libjpeg-turbo chromaprint
# macOS:
brew install flac ffmpeg jpeg-turbo chromaprint
```

If your distro has no `fpcalc` package, drop the static binary into the venv (no
root needed):

```bash
curl -sL https://github.com/acoustid/chromaprint/releases/download/v1.5.1/chromaprint-fpcalc-1.5.1-linux-x86_64.tar.gz \
  | tar xz --strip-components=1 -C venv/bin chromaprint-fpcalc-1.5.1-linux-x86_64/fpcalc
```

**3. Point it at your library** — copy the config and edit the paths:

```bash
cp intake/config.example.toml intake.toml   # then edit `library` and `mp3_target`
```

**4. Sanity check**

```bash
venv/bin/python intake/intake.py --dry-run   # shows what it would do, changes nothing
```

## The workflow: one command

Drop anything into `<library>/_Staging/` (any folder structure, any tags), then:

```bash
venv/bin/python intake/intake.py            # interactive
venv/bin/python intake/intake.py --auto     # cron-friendly: defers questions
venv/bin/python intake/intake.py --dry-run  # show what would happen
venv/bin/python intake/intake.py --sync     # also update the MP3 mirror
```

Phases, automatic unless a decision is genuinely yours to make:

1. **Strip** - junk files deleted (`.nfo .log .m3u .txt`...). Audio (any format),
   `.lrc` lyrics, cover images, and `.pdf`/`.cue` identification aids survive -
   the latter are cleaned up only once their album successfully lands.
2. **Validate** - magic-byte check of every file. Auto-fixes: FLAC data with an
   `.mp3` extension is renamed; FLACs with illegally prepended/appended ID3 tags
   are repaired losslessly. Real anomalies (MP3 data inside a `.flac`, zero-byte
   files, `.wav`/`.m4a` strays) become questions with sane defaults.
3. **Corruption check** - `flac --test` / ffmpeg decode, parallel. Corrupt files
   are quarantined to `_Staging/_Corrupt/` (or deleted/ignored - your call).
4. **Group** - staging is split into album units; bare `CD1`/`Disc 2`/`12 Vinyl 01`
   subfolders merge into their parent album.
5. **Import** - beets + MusicBrainz (tags + acoustic fingerprints) auto-tags and
   files confident matches. Albums with unresolved file problems are held back.
6. **Resolve** - whatever didn't match gets an interactive menu per album:
   full beets TUI, manual placement (gamerips, bootlegs), skip, or delete.
7. **Normalize albumartists** - collab tags like `Bones & cat soup` fragment the
   artist list on Rockbox/Neutron. You pick the canonical primary artist once;
   the folder + albumartist follow it, per-track artist keeps the full credit.
8. **Post-check & sync** - imported files re-verified; cover art settled by the
   source policy below; optional MP3 mirror sync.

### Cover-art source policy

Devices (Rockbox/PictureFlow, Neutron) read an external `cover.jpg`, never the
art embedded in the audio - so intake makes `cover.jpg` match what the files
actually carry, per album, in priority order:

1. **Embedded art wins** - if the tracks carry cover art, it becomes `cover.jpg`
   (already-JPEG art is copied byte-for-byte, lossless; PNG is transcoded once).
   This overrides a wrong cover that fetchart may have downloaded.
2. **Cover Art Archive** - if no track has embedded art, the front cover is
   fetched from the [CAA](https://coverartarchive.org) by the album's MusicBrainz
   release ID, set as `cover.jpg`, *and embedded back into every track* so the
   files become self-describing.
3. **Keep current** - if neither applies (e.g. a gamerip with no MBID), whatever
   cover is already there is left in place.

Audio samples are never modified (art lives in tags), so content keys and the
remembered decisions stay valid. The chosen `cover.jpg` is then deduped /
de-junked / baselined, and the mirror step re-encodes it to a device-color-safe
JPEG (see `docs/ROCKBOX_COVER_ART.md`).

The policy runs for albums beets imports and for manual placements alike. As a
safety net for albums that reach the library some other way (copied in by hand,
say), the mirror sync gives any album with no cover file a device cover made
from its embedded art, and prints a warning listing albums that have no art at
all. Those are the ones that would show a blank cover on the iPod; fix them by
adding a `cover.jpg` to the album folder.

### Pushing the mirror to devices

The MP3 mirror is converted once, locally; devices get a plain rsync. Both steps
are incremental, so adding two albums means seconds of copying, not a full rewrite:

```bash
# iPod (Rockbox), BlackBerry SD card, etc. - always target the device's Music
# folder, NEVER its root (.rockbox lives next to Music/ and --delete would eat it)
rsync -rt --modify-window=2 --delete --exclude='/Playlists/' ~/Music/MP3/ "/run/media/$USER/BlackBerry/music/"
```

Plex playlists ride along: `flac_mp3_sync/playlists.py MP3DIR` (run on the
Plex server) writes one `.m3u8` per playlist into the mirror root with relative
paths (the rsync above carries them to Neutron and similar players), plus a
copy under `Playlists/` with `/Music/...` paths for Rockbox. Smart playlists are
exported as a snapshot, so re-run it before a device sync to refresh them.
Playlists named `[4] ...` are device-specific (e.g. PSP) and are not exported.

For the iPod use `flac_mp3_sync/push_ipod.sh <mountpoint>` instead of the plain
rsync: it puts music in `Music/` and the Rockbox playlists in `/Playlists`
(the folder Rockbox's Playlists menu shows), in one gentle attempt at 1.5 MB/s.
Charge the iPod on a wall charger first and use Disk Mode; if the USB link
drops mid-sync, run `fsck.vfat -a` on it before pushing again.

`-rt` because FAT has no permissions to preserve; `--modify-window=2` because FAT
rounds timestamps to 2 s (without it rsync re-copies everything every run);
`--delete` so library deletions and moves disappear from the device too.

### Decisions are remembered

Every answer is stored in `<library>/.music-tools/decisions.json`, keyed by
**audio content** (FLAC STREAMINFO MD5 / tag-stripped MP3 hash), not by path or
tags. Re-stage the same music years later - after a full restructure, retagging,
or renaming - and it re-files itself with zero questions. The file lives inside
the library so backups carry it. Album lookups also match fuzzily (≥80% of the
same tracks), so an album that gained a bonus track suggests its old decision
as the default.

### Genre and album artist tags

Players that read tags list every distinct genre value and every album artist
they find, so sloppy tags clutter their pages. Each run cleans the albums it
just imported:

- **Genres**: one genre per tag. Semicolon-joined values are split, empty and
  number-only values are dropped, and everything else follows the `genre_map`
  section of `decisions.json` (raw value to the genres to write: one item
  respells, several split, an empty list drops). A joined-looking value with no
  entry ("Rap/Hip Hop", "Pop, Rock") is asked about once and remembered.
- **Album artists**: the multi-value `ALBUMARTISTS` tag is set to the single
  `ALBUMARTIST`, so an album is filed under one artist. Track-level `ARTISTS`
  is left alone, so guests still link to their own artist pages.
- **Artist aliases**: an artist known under several names is credited under
  one. The `artist_alias` section of `decisions.json` maps a name to the name
  to write ("ye" to "Kanye West"), applied to each `ARTISTS` value and to the
  matching names inside the `ARTIST` string. Add entries by hand; nothing is
  guessed.

To apply the rules to the whole library, for example after editing `genre_map`:

```bash
venv/bin/python intake/intake.py --retag --dry-run   # list the changes
venv/bin/python intake/intake.py --retag             # write them
```

## Running on a server (headless)

Nothing here is tied to a particular machine — the pipeline is entirely
path-driven by `intake.toml`, and the decision memory is **portable** (it keys
on audio content, not paths), so the same `decisions.json` replays correctly on
any host. To run the library from a server (e.g. next to Plex):

1. Do the [one-time setup](#one-time-setup) on the server (clone, venv, the
   `apt` line, `intake.toml`).
2. Make `intake.toml` point at the server's library + mirror. For example, when
   Plex serves FLAC from `Music/Official` and you keep the MP3 mirror beside it:

   ```toml
   library    = "/media/devmon/Expansion/Music/Official"
   mp3_target = "/media/devmon/Expansion/Music/Official_mp3"
   bitrate    = "320k"
   jobs       = 8
   ```

   The decision memory lives at `<library>/.music-tools/decisions.json`, i.e.
   `…/Music/Official/.music-tools/decisions.json` — drop your existing
   `decisions.json` there and prior answers carry over with zero re-prompting.
3. Stage new music into `<library>/_Staging/` and run intake. Because there's no
   TTY for interactive prompts in a cron/ssh context, use `--auto` (it defers
   anything that needs a human and files only confident matches):

   ```bash
   venv/bin/python intake/intake.py --auto --sync
   ```
4. Keep the mirror in step with edits made outside intake (tag fixes, new
   `.lrc` lyrics) with a nightly sync. It is a no-op when nothing changed and
   refuses to delete anything if the library drive is not mounted:

   ```cron
   30 3 * * * cd ~/Documents/GitHub/music-library-tools && flock -n /tmp/mp3-sync.lock nice -n 19 ionice -c3 venv/bin/python flac_mp3_sync/sync.py /media/devmon/Expansion/Music/Official /media/devmon/Expansion/Music/Official_mp3 > /tmp/mp3-sync.log 2>&1
   ```

> Note: `beets.db` (`.music-tools/beets.db`) stores **absolute** paths, so a copy
> from another machine is stale — delete it and it rebuilds on the next run.
> `decisions.json` has no such problem and should be carried over.

## Library layout

`Artist/[Year] Album/NN - Title.ext` for everything - release type lives in
tags only (compatible with Plex, Navidrome, Rockbox, Neutron).

```
Artist/[Year] Album/01 - Track Title.flac
Artist/[Year] Album [EP]/01 - ....flac          [EP] suffix cosmetic only
Various Artists/[Year] Compilation/01 - ....flac
Artist/[Year] Multi-Disc Album/101 - ....flac   disc 1, track 1
                               201 - ....flac   disc 2, track 1
```

Multi-disc handling is implemented in [beets/config.yaml](beets/config.yaml)
(`per_disc_numbering` + a `disc_prefix` inline field) and in the organizer.

## Standalone tools

The intake pipeline drives these, but each still works on its own:

| Tool | Purpose |
|---|---|
| `flac_validator/validate.py LIB` | flag non-FLAC audio (extension + magic bytes); `.flac_exempt` lists exempt dirs |
| `corruption_checker/check.py LIB [--jobs N]` | `flac --test` / ffmpeg decode of every file |
| `flac_mp3_sync/sync.py LIB MP3DIR [--dry-run]` | one-way FLAC->MP3 mirror: convert new/changed, delete orphans; cover art capped to device-safe baseline JPEG |
| `flac_mp3_sync/push_ipod.sh MOUNT [MIRROR]` | push the mirror to a mounted Rockbox iPod: music to `Music/`, playlists to `/Playlists`, one attempt at 1.5 MB/s |
| `flac_mp3_sync/playlists.py MP3DIR [--dry-run]` | export Plex music playlists into the mirror as `.m3u8` (read-only on Plex; skips empty and huge ones and the device-specific `[4]` group, removes its own stale exports) |
| `cover_normalizer/normalize.py LIB [--apply]` | dedupe cover art, drop WMP thumbnails, `.jpeg`->`.jpg`, lossless progressive->baseline JPEG for Rockbox/PictureFlow |
| `strip_non_audio/strip.py DIR [--apply]` | delete junk files (keeps all audio, `.lrc`, images, `.pdf`/`.cue`) |
| `library_organizer/organize.py LIB [--apply]` | tag-based restructure of an existing library (multi-disc flattening, Various Artists, cover art) |
| `library_verify/verify.py LIB [--mb] [--mirror MP3DIR]` | read-only library doctor: duplicate audio inside an album, collision-suffix leftovers, albumartist tag vs artist folder, files vs the claimed MusicBrainz release (count + durations), mirror consistency |
| `beets/config.yaml` | beets config: MusicBrainz autotagger, naming scheme, art |

```bash
# beets, standalone:
venv/bin/beet -c beets/config.yaml import ~/Music/Library/_Staging   # interactive
venv/bin/beet -c beets/config.yaml mbsync                            # re-sync tags by MBID
```

## Philosophy

- Fix the original FLAC library first - everything else derives from it
- Dry-run before anything destructive; quarantine over delete
- The MP3 directory is never a source of truth
- A question answered once is never asked again

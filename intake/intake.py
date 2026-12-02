#!/usr/bin/env python3
"""
intake — one command to process everything in _Staging.

    venv/bin/python intake/intake.py                 # interactive (default)
    venv/bin/python intake/intake.py --auto          # no questions: apply stored decisions, defer the rest
    venv/bin/python intake/intake.py --dry-run       # report what would happen
    venv/bin/python intake/intake.py --sync          # also run the MP3 mirror sync at the end

Phases: strip junk -> validate/classify audio -> corruption check -> group into
album units -> replay remembered decisions -> beets quiet import -> interactive
resolution -> albumartist normalization -> companion files -> summary -> mp3 sync.

Every manual answer is remembered in <library>/.music-tools/decisions.json keyed
by audio content, so a re-staged album (even after a future full restructure)
never asks the same question twice. See DESIGN.md.

Exit codes: 0 staging fully processed, 1 error, 2 finished but staging still
holds audio (deferred questions, skipped or held-back units).
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from audio_keys import track_key, album_key
from decision_store import DecisionStore
from artist_normalizer import detect, fold
from genre_normalizer import normalize as normalize_genres, needs_decision, suggest
from beets_runner import BeetsRunner

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "cover_normalizer"))
try:
    from normalize import normalize_album_covers
except ImportError:
    def normalize_album_covers(_d, apply=True):  # graceful no-op if tool absent
        return 0

CORE_AUDIO = {".flac", ".mp3"}
OTHER_AUDIO = {".m4a", ".wav", ".aiff", ".aif", ".ogg", ".oga", ".opus", ".wma",
               ".ape", ".wv", ".alac", ".aac", ".mpc", ".tak", ".shn", ".dsf",
               ".dff", ".dts", ".m4b", ".mka"}
LOSSLESS_OTHER = {".wav", ".aiff", ".aif", ".ape", ".wv", ".alac", ".tak",
                  ".shn", ".dsf", ".dff"}
ALL_AUDIO = CORE_AUDIO | OTHER_AUDIO
COMPANION = {".lrc"}
IMAGES = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp", ".tif", ".tiff"}
KEEP_NAMES = {".keep"}
COVER_UA = "music-library-tools/1.0 (https://github.com/; cover-policy)"
# Useful for identifying a release that fails to match (booklets, cue sheets).
# They stay with the unit through import and are cleaned up only after the
# album lands in the library; unresolved albums keep them in staging.
KEEP_UNTIL_RESOLVED = {".pdf", ".cue"}

# Bare disc subfolders are merged into their parent album unit. Named discs
# ("CD2 - Relapse Refill") stay separate: they are usually their own release.
DISC_DIR_RE = re.compile(r'^(?:\d+["”]?\s+)?(?:cd|disc|disk|vinyl|lp)\s*0*(\d+)$', re.IGNORECASE)

QUARANTINE = "_Corrupt"


# --------------------------------------------------------------------------- ui

class Deferred(Exception):
    """Raised in --auto mode when a question would be needed."""


class UI:
    def __init__(self, auto: bool, dry_run: bool):
        self.auto = auto
        self.dry_run = dry_run
        self.deferred: list[str] = []
        self.answered = 0

    def say(self, msg: str = ""):
        print(msg)

    def head(self, msg: str):
        print(f"\n{'─' * 70}\n{msg}\n{'─' * 70}")

    def ask(self, question: str, choices: dict[str, str], default: str,
            context: str = "") -> str:
        """choices: {key: label}. Returns chosen key. Raises Deferred in --auto."""
        if self.auto or self.dry_run:
            self.deferred.append(context or question)
            raise Deferred(question)
        menu = "  ".join(f"[{k}]{'*' if k == default else ''} {v}" for k, v in choices.items())
        while True:
            try:
                raw = input(f"{question}\n  {menu}\n  > ").strip().lower()
            except EOFError:
                self.deferred.append(context or question)
                raise Deferred(question)
            if not raw:
                raw = default
            if raw in choices:
                self.answered += 1
                return raw
            print(f"  ('{raw}' is not an option)")

    def ask_text(self, question: str, default: str = "", context: str = "") -> str:
        if self.auto or self.dry_run:
            self.deferred.append(context or question)
            raise Deferred(question)
        try:
            raw = input(f"{question} [{default}]\n  > ").strip()
        except EOFError:
            self.deferred.append(context or question)
            raise Deferred(question)
        self.answered += 1
        return raw or default


# ------------------------------------------------------------------- sniffing

def sniff(path: Path) -> str:
    """'flac' | 'flac_id3' (FLAC with illegally prepended ID3v2) | 'mp3' | 'unknown'"""
    try:
        with open(path, "rb") as f:
            head = f.read(10)
            if head[:4] == b"fLaC":
                return "flac"
            if head[:3] == b"ID3" and len(head) >= 10:
                size = (head[6] << 21) | (head[7] << 14) | (head[8] << 7) | head[9]
                f.seek(10 + size)
                after = f.read(4096) or b""
                if after[:4] == b"fLaC":
                    return "flac_id3"
                # skip padding some taggers leave after the ID3 block
                idx = after.find(b"fLaC")
                if 0 <= idx < 4000:
                    return "flac_id3"
                return "mp3"
            if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
                return "mp3"
    except OSError:
        pass
    return "unknown"


def repair_flac(path: Path) -> bool:
    """Make a .flac standards-clean: drop an illegally prepended ID3v2 block and
    trailing ID3v1/APEv2 tags (all of which break strict decoders). The FLAC
    stream itself is untouched, so its STREAMINFO MD5 (our content key) is
    stable across the repair. True if the file passes `flac --test` afterwards."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    start = 0
    if data[:3] == b"ID3" and len(data) > 10:
        size = (data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9]
        cand = 10 + size
        if data[cand:cand + 4] == b"fLaC":
            start = cand
        else:
            idx = data.find(b"fLaC")
            if idx < 0:
                return False
            start = idx
    elif data[:4] != b"fLaC":
        return False
    end = len(data)
    if end - start > 128 and data[end - 128:end - 125] == b"TAG":
        end -= 128
    if end - start > 32 and data[end - 32:end - 24] == b"APETAGEX":
        tag_size = int.from_bytes(data[end - 20:end - 16], "little")
        # flags are LE at footer offset 20..23; the has-header bit is bit 31,
        # i.e. the high bit of the LAST flags byte (end-9), not the first
        has_header = bool(data[end - 9] & 0x80)
        total = tag_size + (32 if has_header else 0)
        if 0 < total < end - start:
            end -= total
    if start == 0 and end == len(data):
        return False  # nothing strippable: corruption is elsewhere
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_bytes(data[start:end])
        result = subprocess.run(["flac", "--test", "--silent", str(tmp)],
                                capture_output=True)
        if result.returncode != 0:
            tmp.unlink(missing_ok=True)
            return False
        os.replace(tmp, path)
        return True
    except OSError:
        tmp.unlink(missing_ok=True)
        return False


def read_tags(path: Path) -> dict:
    """Lowercased tag dict via mutagen (easy interface where possible)."""
    try:
        import mutagen
        audio = mutagen.File(path, easy=True)
        if audio is None or not audio.tags:
            return {}
        out = {}
        for k, v in audio.tags.items():
            if isinstance(v, list) and v:
                out[k.lower()] = str(v[0])
            else:
                out[k.lower()] = str(v)
        return out
    except Exception:
        return {}


def _tag_state(path: Path):
    """(tag object, genres, albumartist, albumartists-or-None, artist,
    artists-or-None) of a FLAC or MP3; None for other formats and unreadable files."""
    ext = path.suffix.lower()
    try:
        if ext == ".flac":
            from mutagen.flac import FLAC
            t = FLAC(path)
            return (t, list(t.get("genre", [])), list(t.get("albumartist", [])),
                    list(t["albumartists"]) if "albumartists" in t else None,
                    list(t.get("artist", [])),
                    list(t["artists"]) if "artists" in t else None)
        if ext == ".mp3":
            from mutagen.id3 import ID3
            t = ID3(path)
            tcon, tpe2 = t.get("TCON"), t.get("TPE2")
            multi = next((f for f in t.getall("TXXX")
                          if f.desc.upper() == "ALBUMARTISTS"), None)
            tpe1 = t.get("TPE1")
            credits = next((f for f in t.getall("TXXX")
                            if f.desc.upper() == "ARTISTS"), None)
            return (t, list(tcon.text) if tcon else [], list(tpe2.text) if tpe2 else [],
                    list(multi.text) if multi else None,
                    list(tpe1.text) if tpe1 else [],
                    list(credits.text) if credits else None)
    except Exception:
        return None
    return None


_CREDIT_SEP = re.compile(r"(\s*[,;&/]\s*|\s+(?:feat\.?|ft\.?|featuring|with|vs\.?|x)\s+)",
                         re.IGNORECASE)


def rename_credits(value: str, alias) -> str:
    """A track artist string with each credited name run through the alias map.
    'JAY-Z & Ye' with Ye -> Kanye West gives 'JAY-Z & Kanye West'; a name that
    only contains an alias ('Yeat') is left alone."""
    parts = _CREDIT_SEP.split(value)
    return "".join(alias(p) or p if i % 2 == 0 else p for i, p in enumerate(parts))


def plan_retag(path: Path, lookup, alias=None) -> dict:
    """Tag changes the library rules call for on one file, as {field: (old, new)}.

    genres        current GENRE values run through the genre map
    albumartists  the multi-value ALBUMARTISTS tag reduced to the one canonical
                  ALBUMARTIST. MusicBrainz fills it with every credited performer
                  (composer, orchestra, conductor...), and players that read it
                  list each of them as an album artist.
    artists       each ARTISTS value run through the artist alias map (an
                  artist's other names -> the one name to credit), so one
                  person does not end up with two artist pages
    artist        the ARTIST display string, same renames
    Empty dict when the file is already right."""
    state = _tag_state(path)
    if state is None:
        return {}
    _, genres, albumartist, albumartists, artist, artists = state
    plan = {}
    if alias is not None:
        if artists is not None:
            renamed = list(dict.fromkeys(alias(a) or a for a in artists))
            if renamed != artists:
                plan["artists"] = (artists, renamed)
        renamed = [rename_credits(a, alias) for a in artist]
        if renamed != artist:
            plan["artist"] = (artist, renamed)
    wanted = normalize_genres(genres, lookup)
    if wanted != genres:
        plan["genres"] = (genres, wanted)
    if albumartists is not None and len(albumartist) == 1 and albumartists != albumartist:
        plan["albumartists"] = (albumartists, albumartist)
    return plan


def apply_retag(path: Path, plan: dict) -> bool:
    state = _tag_state(path)
    if state is None or not plan:
        return False
    t = state[0]
    try:
        if path.suffix.lower() == ".flac":
            if "genres" in plan:
                if plan["genres"][1]:
                    t["genre"] = plan["genres"][1]
                elif "genre" in t:
                    del t["genre"]
            if "albumartists" in plan:
                t["albumartists"] = plan["albumartists"][1]
            if "artists" in plan:
                t["artists"] = plan["artists"][1]
            if "artist" in plan:
                t["artist"] = plan["artist"][1]
        else:
            from mutagen.id3 import TCON, TPE1, TXXX
            if "artists" in plan:
                for frame in t.getall("TXXX"):
                    if frame.desc.upper() == "ARTISTS":
                        t.delall(f"TXXX:{frame.desc}")
                t.add(TXXX(encoding=3, desc="ARTISTS", text=plan["artists"][1]))
            if "artist" in plan:
                t.delall("TPE1")
                t.add(TPE1(encoding=3, text=plan["artist"][1]))
            if "genres" in plan:
                t.delall("TCON")
                if plan["genres"][1]:
                    t.add(TCON(encoding=3, text=plan["genres"][1]))
            if "albumartists" in plan:
                for frame in t.getall("TXXX"):
                    if frame.desc.upper() == "ALBUMARTISTS":
                        t.delall(f"TXXX:{frame.desc}")
                t.add(TXXX(encoding=3, desc="ALBUMARTISTS", text=plan["albumartists"][1]))
        t.save()
        return True
    except Exception:
        return False


def parse_intlike(raw: str) -> int:
    try:
        return int(str(raw).split("/")[0])
    except (ValueError, AttributeError):
        return 0


def sanitize(name: str, max_bytes: int = 180) -> str:
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    name = re.sub(r"[\x00-\x1f]", "", name)
    name = name.strip(". ") or "_"
    # FAT (iPod/SD) caps names at 255 bytes; classical movement titles get long.
    # Clamp at a UTF-8 character boundary, leaving room for 'NNN - ' and '.flac'.
    while len(name.encode("utf-8")) > max_bytes:
        name = name[:-1].rstrip(". ") or "_"
    return name


_THUMBNAIL_JUNK_RE = re.compile(r"^(albumartsmall|albumart_\{)", re.IGNORECASE)


def _is_thumbnail_junk(name: str) -> bool:
    """Windows Media Player thumbnail caches that should never be kept as art."""
    return bool(_THUMBNAIL_JUNK_RE.match(name))


def _first_audio(album_dir: Path) -> Path | None:
    return next((f for f in sorted(album_dir.rglob("*"))
                 if f.is_file() and f.suffix.lower() in ALL_AUDIO), None)


def _embedded_art(track: Path):
    """(bytes, mime) of a track's front-cover art, or None. Reads FLAC/MP3/M4A."""
    try:
        import mutagen
        from mutagen.mp4 import MP4Cover
        audio = mutagen.File(track)
    except Exception:
        return None
    if audio is None:
        return None
    pics = getattr(audio, "pictures", None)                 # FLAC
    if pics:
        p = next((x for x in pics if getattr(x, "type", 3) == 3), pics[0])
        return p.data, (p.mime or "image/jpeg")
    tags = getattr(audio, "tags", None)
    if tags is not None:
        try:                                                # MP3 (ID3 APIC)
            apics = tags.getall("APIC")
            if apics:
                p = next((x for x in apics if x.type == 3), apics[0])
                return p.data, (p.mime or "image/jpeg")
        except Exception:
            pass
        if "covr" in tags:                                  # M4A / ALAC
            c = tags["covr"][0]
            mime = "image/png" if c.imageformat == MP4Cover.FORMAT_PNG else "image/jpeg"
            return bytes(c), mime
    return None


def _write_cover_jpg(data: bytes, mime: str, dst: Path) -> bool:
    """Write image bytes to dst as cover.jpg. Already-JPEG bytes are copied
    verbatim (lossless); PNG/WebP/etc. are transcoded once via ffmpeg."""
    if data[:3] == b"\xff\xd8\xff" or "jpeg" in mime or "jpg" in mime:
        dst.write_bytes(data)
        return dst.exists() and dst.stat().st_size > 0
    tmp_in = dst.with_name("_emb_src")
    tmp_out = dst.with_name("_emb_out.jpg")
    tmp_in.write_bytes(data)
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(tmp_in), "-an",
         "-frames:v", "1", "-update", "1", "-q:v", "2", str(tmp_out)],
        capture_output=True)
    tmp_in.unlink(missing_ok=True)
    ok = r.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 0
    if ok:
        os.replace(tmp_out, dst)
    else:
        tmp_out.unlink(missing_ok=True)
    return ok


def _embed_art_into_tracks(album_dir: Path, data: bytes, mime: str) -> int:
    """Embed front-cover art into every audio track; return how many were set.
    Audio samples are untouched, so content keys / decisions stay valid."""
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import ID3, APIC, ID3NoHeaderError
    from mutagen.mp4 import MP4, MP4Cover
    n = 0
    for f in sorted(album_dir.rglob("*")):
        if not (f.is_file() and f.suffix.lower() in ALL_AUDIO):
            continue
        ext = f.suffix.lower()
        try:
            if ext == ".flac":
                a = FLAC(f); a.clear_pictures()
                pic = Picture(); pic.type = 3; pic.mime = mime; pic.data = data
                a.add_picture(pic); a.save()
            elif ext == ".mp3":
                try:
                    a = ID3(f)
                except ID3NoHeaderError:
                    a = ID3()
                a.delall("APIC")
                a.add(APIC(encoding=3, mime=mime, type=3, desc="", data=data))
                a.save(f)
            elif ext in (".m4a", ".alac", ".m4b"):
                a = MP4(f)
                fmt = MP4Cover.FORMAT_PNG if "png" in mime else MP4Cover.FORMAT_JPEG
                a["covr"] = [MP4Cover(data, imageformat=fmt)]
                a.save()
            else:
                continue
            n += 1
        except Exception:
            pass
    return n


def _fetch_caa_front(mbid: str):
    """(bytes, mime) of the Cover Art Archive front image for a release MBID, or
    None. CAA redirects to the Internet Archive; urllib follows the redirect."""
    if not mbid:
        return None
    import urllib.request
    req = urllib.request.Request(
        f"https://coverartarchive.org/release/{mbid}/front",
        headers={"User-Agent": COVER_UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
            mime = resp.headers.get("Content-Type", "image/jpeg")
    except Exception:
        return None
    if not data:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    return data, mime


def _drop_other_cover_files(album_dir: Path, keep: Path) -> None:
    """Remove other primary-cover-named images so only `keep` remains (a stale
    folder.jpg/front.jpg would otherwise shadow the chosen cover on devices)."""
    for p in album_dir.iterdir():
        if (p.is_file() and p.suffix.lower() in IMAGES
                and p.stem.lower() in ("cover", "folder", "front")
                and p.resolve() != keep.resolve()):
            p.unlink(missing_ok=True)


def apply_cover_policy(album_dir: Path, mbid: str | None = None,
                       fetch: bool = True) -> str:
    """Cover-source policy for one album dir. Returns the source used:

      'embedded' - a track carried art -> written to cover.jpg (embedded wins,
                   overriding whatever fetchart downloaded)
      'caa'      - no embedded art; fetched from the Cover Art Archive by MBID,
                   set as cover.jpg AND embedded back into every track
      'kept'     - neither applied; whatever cover beets/fetchart left is left

    Devices (Rockbox/PictureFlow) read external cover.jpg, never embedded art,
    so this guarantees cover.jpg matches what the audio files actually carry.
    Audio samples are never modified, so content keys / decisions stay valid."""
    track = _first_audio(album_dir)
    if track is None:
        return "kept"
    cover = album_dir / "cover.jpg"
    art = _embedded_art(track)
    if art and _write_cover_jpg(art[0], art[1], cover):
        _drop_other_cover_files(album_dir, cover)
        return "embedded"
    if fetch and mbid:
        got = _fetch_caa_front(mbid)
        if got and _write_cover_jpg(got[0], got[1], cover):
            _drop_other_cover_files(album_dir, cover)
            _embed_art_into_tracks(album_dir, got[0], got[1])
            return "caa"
    return "kept"


def unique_path(p: Path) -> Path:
    """p itself if free, else 'stem (N).suffix' — never overwrite anything."""
    if not p.exists():
        return p
    n = 1
    while True:
        cand = p.with_name(f"{p.stem} ({n}){p.suffix}")
        if not cand.exists():
            return cand
        n += 1


_LRC_LINE_RE = re.compile(r"^\[\d{2}:\d{2}")
_LRCLIB_API = "https://lrclib.net/api/get"
_LRCLIB_UA = "music-library-tools/1.0"


def _is_lrc(text: str) -> bool:
    return any(_LRC_LINE_RE.match(ln) for ln in text.splitlines())


def _fetch_lrclib(path: Path) -> str | None:
    """Query LRCLib for synced lyrics using file tags. Returns LRC text or None."""
    try:
        suffix = path.suffix.lower()
        if suffix == ".flac":
            from mutagen.flac import FLAC
            audio = FLAC(str(path))
            get = lambda k: (audio.get(k) or [""])[0]
            artist = get("artist") or get("albumartist")
            title = get("title")
            album = get("album")
            duration = audio.info.length
        elif suffix == ".mp3":
            from mutagen.mp3 import MP3
            audio = MP3(str(path))
            tags = audio.tags
            if not tags:
                return None
            def id3(k): f = tags.get(k); return str(f) if f else ""
            artist = id3("TPE1") or id3("TPE2")
            title = id3("TIT2")
            album = id3("TALB")
            duration = audio.info.length
        else:
            return None
        if not artist or not title:
            return None
        params = {
            "artist_name": artist, "track_name": title,
            "album_name": album, "duration": str(int(duration)),
        }
        url = _LRCLIB_API + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": _LRCLIB_UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
            synced = data.get("syncedLyrics")
            if synced and _is_lrc(synced):
                return synced
        time.sleep(0.3)
    except Exception:
        pass
    return None


# --------------------------------------------------------------------- units

@dataclass
class Unit:
    """One album-shaped group of audio files in staging."""
    dir: Path
    files: list[Path] = field(default_factory=list)   # audio files
    keys: dict[Path, str] = field(default_factory=dict)
    loose: bool = False

    @property
    def key(self) -> str | None:
        ks = [k for k in self.keys.values() if k]
        return album_key(ks) if ks else None

    def audio_left(self) -> list[Path]:
        if self.loose:
            # staging root: only direct children — never sweep up other units
            return [f for f in self.dir.iterdir()
                    if f.is_file() and f.suffix.lower() in ALL_AUDIO]
        return [f for f in self.dir.rglob("*") if f.is_file() and f.suffix.lower() in ALL_AUDIO]


def discover_units(staging: Path) -> list[Unit]:
    units: dict[Path, Unit] = {}
    for root, dirs, files in os.walk(staging):
        rp = Path(root)
        if QUARANTINE in rp.relative_to(staging).parts:
            dirs[:] = []
            continue
        audio = sorted(rp / f for f in files if Path(f).suffix.lower() in ALL_AUDIO)
        if not audio:
            continue
        if rp == staging:
            unit = units.setdefault(rp, Unit(dir=rp, loose=True))
        elif DISC_DIR_RE.match(rp.name) and rp.parent != staging:
            # disc folder inside an album dir merges into the parent; a disc
            # folder directly at staging root must NOT make the root a unit
            unit = units.setdefault(rp.parent, Unit(dir=rp.parent))
        else:
            unit = units.setdefault(rp, Unit(dir=rp))
        unit.files.extend(audio)
    return sorted(units.values(), key=lambda u: str(u.dir))


# ------------------------------------------------------------------ pipeline

class Pipeline:
    def __init__(self, cfg: dict, args):
        self.library = Path(cfg["library"]).expanduser().resolve()
        self.staging = Path(cfg.get("staging", self.library / "_Staging")).expanduser().resolve()
        self.mp3_target = cfg.get("mp3_target", "")
        self.bitrate = cfg.get("bitrate", "320k")
        self.jobs = int(cfg.get("jobs", 4))
        self.auto_sync = bool(cfg.get("auto_sync", False))
        self.args = args
        self.ui = UI(auto=args.auto, dry_run=args.dry_run)

        tools_dir = self.library / ".music-tools"
        self.store = DecisionStore(tools_dir / "decisions.json")
        self.lock_path = tools_dir / "intake.lock"

        beets_config = Path(cfg.get("beets_config", REPO_ROOT / "beets" / "config.yaml"))
        venv_bin = Path(sys.executable).parent
        fpcalc = venv_bin / "fpcalc"
        self.runner = BeetsRunner(
            beet_bin=venv_bin / "beet",
            base_config=beets_config,
            library_dir=self.library,
            db_path=Path(cfg.get("beets_db", tools_dir / "beets.db")),
            fpcalc=fpcalc if fpcalc.exists() else None,
            log_path=tools_dir / "import.log",
        )

        self.stats: dict[str, int] = {}
        self.imported_albums: list[dict] = []   # beets album dicts imported this run
        self.placed_dirs: list[Path] = []       # album dirs filled by manual placement
        self.seen_album_ids: set[str] = set()   # every album id observed this run,
                                                # incl. ones from failed imports
        self.deleted_files: list[Path] = []
        self.held: set[Path] = set()            # files with unresolved problems:
                                                # their whole unit is held back from import

    # --- helpers ---

    def bump(self, stat: str, n: int = 1):
        self.stats[stat] = self.stats.get(stat, 0) + n

    def known_artists(self) -> set[str]:
        """Artist names for split-suggestion preference (library dirs + map values)."""
        dirs = {d.name for d in self.library.iterdir()
                if d.is_dir() and not d.name.startswith((".", "_"))}
        dirs.update(self.store.data["artist_map"].values())
        return dirs

    def confirmed_artists(self) -> set[str]:
        """Values the user explicitly confirmed as single artists (identity maps)."""
        return {raw for raw, canon in self.store.data["artist_map"].items()
                if raw == fold(canon)}

    def delete(self, path: Path, why: str):
        rel = path.relative_to(self.staging)
        if self.args.dry_run:
            self.ui.say(f"  would delete ({why}): {rel}")
        else:
            path.unlink()
            self.ui.say(f"  deleted ({why}): {rel}")
        self.deleted_files.append(path)
        self.bump("deleted")

    # --- phase 1: strip ---

    def phase_strip(self):
        self.ui.head("Phase 1/8 · Strip non-audio junk")
        kept_ext = ALL_AUDIO | COMPANION | IMAGES | KEEP_UNTIL_RESOLVED
        junk = []
        for root, dirs, files in os.walk(self.staging):
            rp = Path(root)
            if QUARANTINE in rp.relative_to(self.staging).parts:
                dirs[:] = []
                continue
            for f in files:
                p = rp / f
                if p.suffix.lower() not in kept_ext and f not in KEEP_NAMES:
                    junk.append(p)
        for p in sorted(junk):
            self.delete(p, "junk")
        self._remove_empty_dirs()
        if not junk:
            self.ui.say("  nothing to strip")

    def _remove_empty_dirs(self):
        if self.args.dry_run:
            return
        for root, dirs, files in os.walk(self.staging, topdown=False):
            rp = Path(root)
            if rp == self.staging or QUARANTINE in rp.parts:
                continue
            try:
                rp.rmdir()
            except OSError:
                pass

    # --- phase 2: validate / classify ---

    def phase_validate(self):
        self.ui.head("Phase 2/8 · Validate & classify audio")
        actions = 0
        for root, dirs, files in os.walk(self.staging):
            rp = Path(root)
            if QUARANTINE in rp.relative_to(self.staging).parts:
                dirs[:] = []
                continue
            for f in sorted(files):
                p = rp / f
                ext = p.suffix.lower()
                if ext not in ALL_AUDIO:
                    continue
                if p.stat().st_size == 0:
                    actions += self._handle_zero_byte(p)
                    continue
                if ext == ".flac" or ext == ".mp3":
                    actions += self._validate_core(p)
        # non-flac/mp3 audio is decided per directory (one question per album)
        actions += self._handle_other_audio()
        if not actions:
            self.ui.say("  all audio files look sane")

    def _handle_zero_byte(self, p: Path) -> int:
        try:
            choice = self.ui.ask(f"Zero-byte file: {p.relative_to(self.staging)}",
                                 {"d": "delete", "s": "skip"}, "d", context=str(p))
        except Deferred:
            self.held.add(p)
            return 1
        if choice == "d":
            self.delete(p, "zero-byte")
        else:
            self.held.add(p)
        return 1

    def _validate_core(self, p: Path) -> int:
        ext = p.suffix.lower()
        kind = sniff(p)
        rel = p.relative_to(self.staging)
        if ext == ".flac" and kind == "flac":
            return 0
        if ext == ".flac" and kind == "flac_id3":
            if self.args.dry_run:
                self.ui.say(f"  would strip prepended ID3 block: {rel}")
                return 1
            if repair_flac(p):
                self.ui.say(f"  fixed: stripped illegal ID3 wrapping: {rel}")
                self.bump("flac_repaired")
            else:
                self.ui.say(f"  WARNING could not fix ID3-wrapped flac (held back): {rel}")
                self.held.add(p)
            return 1
        if ext == ".flac" and kind == "mp3":
            try:
                choice = self.ui.ask(
                    f"'{rel}' has a .flac extension but contains MP3 data.",
                    {"r": "rename to .mp3 (and allow)", "d": "delete", "s": "skip"},
                    "r", context=str(p))
            except Deferred:
                self.held.add(p)
                return 1
            if choice == "s":
                self.held.add(p)
            if choice == "r" and not self.args.dry_run:
                new = unique_path(p.with_suffix(".mp3"))
                p.rename(new)
                key = track_key(new)
                if key:
                    self.store.set_track(key, allowed_mp3=True, note="was fake flac")
                self.ui.say(f"  renamed -> {new.name}")
                self.bump("renamed")
            elif choice == "d":
                self.delete(p, "fake flac")
            return 1
        if ext == ".mp3" and kind == "flac":
            if not self.args.dry_run:
                new = unique_path(p.with_suffix(".flac"))
                p.rename(new)
                self.ui.say(f"  renamed (FLAC data): {rel} -> {new.name}")
            else:
                self.ui.say(f"  would rename (FLAC data): {rel} -> .flac")
            self.bump("renamed")
            return 1
        if ext == ".mp3" and kind == "mp3":
            return 0  # acceptability is decided per album unit during resolution
        if kind == "unknown":
            try:
                choice = self.ui.ask(
                    f"'{rel}' is not recognizable audio (corrupt header?).",
                    {"d": "delete", "s": "skip"}, "s", context=str(p))
            except Deferred:
                self.held.add(p)
                return 1
            if choice == "d":
                self.delete(p, "unrecognized")
            else:
                self.held.add(p)
            return 1
        return 0

    def _handle_other_audio(self) -> int:
        by_dir: dict[Path, list[Path]] = {}
        for root, dirs, files in os.walk(self.staging):
            rp = Path(root)
            if QUARANTINE in rp.relative_to(self.staging).parts:
                dirs[:] = []
                continue
            for f in sorted(files):
                p = rp / f
                if p.suffix.lower() in OTHER_AUDIO:
                    by_dir.setdefault(rp, []).append(p)
        actions = 0
        for d, paths in sorted(by_dir.items()):
            # honor remembered "keep as-is" decisions before asking anything
            kept_before = [p for p in paths
                           if self.store.track(track_key(p) or "").get("format") == "keep"]
            if kept_before:
                self.ui.say(f"  (previously allowed) {len(kept_before)} non-core "
                            f"audio file(s) in {d.relative_to(self.staging) if d != self.staging else '.'}")
                paths = [p for p in paths if p not in kept_before]
                if not paths:
                    continue
            exts = sorted({p.suffix.lower() for p in paths})
            rel = d.relative_to(self.staging) if d != self.staging else Path(".")
            lossless = all(e in LOSSLESS_OTHER for e in exts)
            if lossless:
                choices = {"c": "convert to FLAC (lossless)", "k": "keep as-is (allow)",
                           "d": "delete", "s": "skip"}
                default = "c"
            else:
                choices = {"k": "keep as-is (allow)", "m": "convert to MP3 320k",
                           "d": "delete", "s": "skip"}
                default = "k"
            try:
                choice = self.ui.ask(
                    f"'{rel}' contains {len(paths)} non-FLAC/MP3 audio file(s) ({', '.join(exts)}).",
                    choices, default, context=str(d))
            except Deferred:
                self.held.update(paths)
                actions += 1
                continue
            actions += 1
            for p in paths:
                if choice == "c":
                    self._convert(p, ".flac", ["-c:a", "flac"])
                elif choice == "m":
                    self._convert(p, ".mp3", ["-codec:a", "libmp3lame", "-b:a", self.bitrate])
                elif choice == "k":
                    key = track_key(p)
                    if key:
                        self.store.set_track(key, format="keep", note=f"kept {p.suffix}")
                elif choice == "d":
                    self.delete(p, "non-core audio")
                else:
                    self.held.add(p)
        return actions

    def _convert(self, src: Path, new_ext: str, codec_args: list[str]):
        if self.args.dry_run:
            self.ui.say(f"  would convert: {src.name} -> {src.with_suffix(new_ext).name}")
            return
        # never clobber an existing sibling (Song.wav next to a real Song.flac)
        dst = unique_path(src.with_suffix(new_ext))
        # -map 0:a drops embedded cover art; rescue it as a file first
        if not any(p.suffix.lower() in IMAGES for p in src.parent.iterdir()):
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(src), "-an", "-frames:v", "1",
                 str(src.parent / "cover.jpg")],
                capture_output=True)
            cov = src.parent / "cover.jpg"
            if cov.exists() and cov.stat().st_size == 0:
                cov.unlink()
        result = subprocess.run(
            ["ffmpeg", "-y", "-i", str(src), "-map_metadata", "0", "-map", "0:a",
             *codec_args, str(dst)],
            capture_output=True, text=True)
        if result.returncode == 0:
            src.unlink()
            self.ui.say(f"  converted: {src.name} -> {dst.name}")
            self.bump("converted")
        else:
            dst.unlink(missing_ok=True)
            self.held.add(src)
            self.ui.say(f"  ERROR converting {src.name} (held back): {result.stderr.strip().splitlines()[-1] if result.stderr else 'unknown'}")

    # --- phase 3: corruption ---

    def phase_corruption(self):
        self.ui.head("Phase 3/8 · Corruption check")
        targets = []
        for root, dirs, files in os.walk(self.staging):
            rp = Path(root)
            if QUARANTINE in rp.relative_to(self.staging).parts:
                dirs[:] = []
                continue
            for f in sorted(files):
                p = rp / f
                if p.suffix.lower() in ALL_AUDIO and p.stat().st_size > 0:
                    targets.append(p)
        if not targets:
            self.ui.say("  no audio to check")
            return
        # content already decode-verified clean in an earlier pass never needs
        # re-decoding: hashing the header/stream is ~100x cheaper than decode
        cache_path = self.library / ".music-tools" / "clean-cache.json"
        try:
            clean_cache = set(json.loads(cache_path.read_text())) if cache_path.exists() else set()
        except (OSError, ValueError):
            clean_cache = set()
        if clean_cache:
            skipped = 0
            remaining = []
            with ThreadPoolExecutor(max_workers=self.jobs) as ex:
                for p, key in zip(targets, ex.map(track_key, targets)):
                    if key and key in clean_cache:
                        skipped += 1
                    else:
                        remaining.append(p)
            if skipped:
                self.ui.say(f"  {skipped} file(s) previously verified clean — skipped")
            targets = remaining
        if not targets:
            self.ui.say("  nothing new to decode")
            return
        corrupt: list[tuple[Path, str]] = []
        newly_clean: list[Path] = []
        checked = 0
        with ThreadPoolExecutor(max_workers=self.jobs) as ex:
            futures = {ex.submit(self._check_one, p): p for p in targets}
            for fut in as_completed(futures):
                p, ok, err = fut.result()
                checked += 1
                if not ok:
                    corrupt.append((p, err))
                else:
                    newly_clean.append(p)
        self.ui.say(f"  checked {checked} file(s): {len(corrupt)} corrupt")
        if newly_clean and not self.args.dry_run:
            with ThreadPoolExecutor(max_workers=self.jobs) as ex:
                clean_cache.update(k for k in ex.map(track_key, newly_clean) if k)
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(clean_cache)))
            os.replace(tmp, cache_path)
        quarantined_roots: set[Path] = set()
        for p, err in sorted(corrupt):
            rel = p.relative_to(self.staging)
            if any(root in p.parents for root in quarantined_roots):
                continue  # whole album already quarantined this run
            # Strippable tag wrappers (leading ID3v2 / trailing ID3v1/APE) are a
            # common cause of FLAC "corruption" — repair silently before asking.
            if p.suffix.lower() == ".flac" and not self.args.dry_run and repair_flac(p):
                self.ui.say(f"  auto-repaired (illegal tag wrapping): {rel}")
                self.bump("flac_repaired")
                continue
            key = track_key(p)
            if key and self.store.track(key).get("corrupt") == "ignore":
                self.ui.say(f"  (previously ignored) {rel}")
                continue
            first_err = err.splitlines()[0] if err else "decode error"
            # Policy: an album containing corruption never imports as-is. The
            # decision is album-level; only an explicit "ignore" lets it through.
            try:
                choice = self.ui.ask(
                    f"CORRUPT: {rel}\n    {first_err}",
                    {"q": f"quarantine WHOLE album to {QUARANTINE}/",
                     "d": "delete file (album imports without it)",
                     "i": "ignore (remember: plays fine)",
                     "s": "skip (album stays held in staging)"}, "q", context=str(p))
            except Deferred:
                self.held.add(p)
                continue
            if choice == "s":
                self.held.add(p)
                continue
            if choice == "d":
                self.delete(p, "corrupt")
            elif choice == "q":
                root = self._unit_root(p)
                root_rel = root.relative_to(self.staging)
                if not self.args.dry_run:
                    qdst = unique_path(self.staging / QUARANTINE / root_rel)
                    qdst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(root), qdst)
                quarantined_roots.add(root)
                self.ui.say(f"  quarantined whole album: {root_rel}")
                self.bump("quarantined_albums")
            elif choice == "i" and key:
                self.store.set_track(key, corrupt="ignore")

    def _unit_root(self, p: Path) -> Path:
        """The album dir a staged file belongs to (disc subfolders fold into
        their parent, same as unit discovery)."""
        d = p.parent
        if d != self.staging and DISC_DIR_RE.match(d.name) and d.parent != self.staging:
            d = d.parent
        return d if d != self.staging else p.parent

    @staticmethod
    def _check_one(p: Path) -> tuple[Path, bool, str]:
        if p.suffix.lower() == ".flac":
            r = subprocess.run(["flac", "--test", "--silent", str(p)],
                               capture_output=True, text=True)
            return p, r.returncode == 0, (r.stderr or "").strip()
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(p),
                            "-map", "0:a", "-f", "null", "-"],
                           capture_output=True, text=True)
        err = (r.stderr or "").strip()
        return p, not err and r.returncode == 0, err

    # --- phase 4: group ---

    def phase_group(self) -> list[Unit]:
        self.ui.head("Phase 4/8 · Group into album units")
        # un-nesting can expose further nesting (doubly-nested units move along
        # with their parent), so iterate until a pass moves nothing
        for _ in range(8):
            units = discover_units(self.staging)
            if not self._relocate_nested_units(units):
                break
        units = discover_units(self.staging)
        if not units:
            self.ui.say("  staging is empty")
            return []
        self.ui.say(f"  {len(units)} unit(s); computing content keys...")
        all_files = [(u, f) for u in units for f in u.files]
        with ThreadPoolExecutor(max_workers=self.jobs) as ex:
            futures = {ex.submit(track_key, f): (u, f) for u, f in all_files}
            for fut in as_completed(futures):
                u, f = futures[fut]
                u.keys[f] = fut.result()
        for u in units:
            rel = u.dir.relative_to(self.staging) if u.dir != self.staging else Path("<staging root>")
            tag = " (loose files)" if u.loose else ""
            self.ui.say(f"    {rel}{tag}: {len(u.files)} track(s)")
        return self._check_unit_content_dupes(units)

    def _check_unit_content_dupes(self, units: list[Unit]) -> list[Unit]:
        """Two files in one unit with the same content key means the same audio
        under two names: a double-staged copy, or a broken rip where one track
        was cloned across the disc (every file still passes flac -t, so only a
        cross-file check can see it). Never import such a unit silently."""
        kept: list[Unit] = []
        for u in units:
            groups: dict[str, list[Path]] = {}
            for f, k in u.keys.items():
                if k:
                    groups.setdefault(k, []).append(f)
            dup_groups = [sorted(fs) for fs in groups.values() if len(fs) > 1]
            if not dup_groups:
                kept.append(u)
                continue
            extra = sum(len(fs) - 1 for fs in dup_groups)
            rel = u.dir.relative_to(self.staging) if u.dir != self.staging else Path("<staging root>")
            try:
                choice = self.ui.ask(
                    f"  '{rel}' holds {extra} content-duplicate audio file(s) "
                    f"(identical audio under different names — double copy or "
                    f"broken rip). Drop the duplicates, keeping one of each?",
                    {"d": "drop duplicates", "k": "keep all (import as-is)",
                     "h": "hold unit (stays in staging)"}, "d",
                    context=str(u.dir))
            except Deferred:
                self.ui.say(f"    held (content duplicates): {rel}")
                continue
            if choice == "h":
                continue
            if choice == "d" and not self.args.dry_run:
                for fs in dup_groups:
                    keeper = fs[0]
                    for f in fs[1:]:
                        self._adopt_lrc(f, keeper)
                        lrc = f.with_suffix(".lrc")
                        if lrc.exists():
                            lrc.unlink()
                        f.unlink()
                        u.keys.pop(f, None)
                        if f in u.files:
                            u.files.remove(f)
                        self.bump("unit_dupes_dropped")
                self.ui.say(f"    dropped {extra} duplicate(s) from {rel}")
            kept.append(u)
        return kept

    def _relocate_nested_units(self, units: list[Unit]) -> bool:
        """A unit physically inside another unit's dir (a NAMED disc folder like
        'CD2 - Relapse Refill', which is its own release) confuses beets: its
        multi-disc heuristics re-merge the subfolder into the parent's import.
        Move nested units up to the staging root so physical layout matches the
        logical grouping. Returns True if anything moved."""
        moved = False
        dirs = [u.dir for u in units if not u.loose]
        for unit in units:
            if unit.loose or not unit.dir.exists():
                continue  # may have vanished when an ancestor unit moved
            if not any(o != unit.dir and o in unit.dir.parents for o in dirs):
                continue
            target = self.staging / unit.dir.name
            if target.exists() or any(d.name == unit.dir.name and d != unit.dir
                                      for d in dirs):
                target = self.staging / f"{unit.dir.parent.name} - {unit.dir.name}"
            n = 1
            while target.exists():
                target = self.staging / f"{unit.dir.parent.name} - {unit.dir.name} ({n})"
                n += 1
            if self.args.dry_run:
                self.ui.say(f"  would un-nest: {unit.dir.relative_to(self.staging)}"
                            f" -> {target.name}")
                continue
            old = unit.dir
            shutil.move(str(old), target)
            # held entries are keyed by path; keep them pointing at the files
            for h in [h for h in self.held if old in h.parents]:
                self.held.discard(h)
                self.held.add(target / h.relative_to(old))
            self.ui.say(f"  un-nested: {old.relative_to(self.staging)} -> {target.name}")
            moved = True
        return moved

    # --- phase 5+6: replay & quiet import ---

    def phase_import(self, units: list[Unit]) -> tuple[list[Unit], dict]:
        self.ui.head("Phase 5/8 · Import (replays + MusicBrainz quiet pass)")
        leftovers: list[Unit] = []
        fuzzy_defaults: dict[str, dict] = {}
        for unit in units:
            rel = unit.dir.relative_to(self.staging) if unit.dir != self.staging else Path("<staging root>")
            held_here = [f for f in unit.files if f in self.held]
            if held_here:
                self.ui.say(f"  ⏸ held back ({len(held_here)} unresolved file(s)): {rel}")
                self.bump("held")
                continue
            akey = unit.key
            stored = self.store.album(akey) if akey else {}
            lrc_map = self._collect_lrc_map(unit)

            if stored.get("action") == "asis":
                self.ui.say(f"  ↻ replaying manual placement: {rel}")
                if not self.args.dry_run:
                    self._manual_place(unit, stored["artist"], stored.get("album", ""),
                                       stored.get("year", ""), remember=False,
                                       replay=True)
                self.bump("replayed")
                continue

            if unit.loose:
                leftovers.append(unit)
                continue

            search_id = stored.get("mbid") if stored.get("action") == "mbid" else None
            if search_id:
                self.ui.say(f"  ↻ replaying MusicBrainz match: {rel}")
                self.bump("replayed")
                if not self.args.dry_run and self._dedupe_against_library(unit, search_id):
                    continue
            elif akey and self.store.failed_recently(akey):
                # a quiet match against the same content failed within 72h:
                # don't burn MusicBrainz queries repeating it
                self.ui.say(f"  ⏭ recently unmatched, straight to resolution: {rel}")
                leftovers.append(unit)
                fz = self.store.fuzzy_album(list(filter(None, unit.keys.values())))
                if fz:
                    fuzzy_defaults[akey] = fz[1]
                continue
            else:
                self.ui.say(f"  → quiet import: {rel}")

            if self.args.dry_run:
                continue
            # beets prints $added at whole-second precision; align the marker
            t0 = datetime.now().replace(microsecond=0)
            proc = self.runner.quiet_import(unit.dir, search_id=search_id)
            if proc.returncode != 0:
                self.ui.say(f"      ERROR beets import failed (rc={proc.returncode}) "
                            f"— unit left in staging")
                for line in (proc.stderr or "").strip().splitlines()[-3:]:
                    self.ui.say(f"        {line}")
                self.bump("beets_errors")
                # albums beets created before failing must not be absorbed by
                # the next unit's same-second _record_import window
                self.seen_album_ids.update(
                    a["id"] for a in self.runner.albums_added_since(t0))
                continue
            if unit.audio_left():
                # record any PARTIAL import now: attribution is by content key,
                # and leaving it unrecorded would let the next unit absorb it
                # through the same-second window
                partial = self._record_import(unit, t0)
                if partial:
                    self._attach_lrc(partial, lrc_map)
                fz = self.store.fuzzy_album(list(filter(None, unit.keys.values())))
                if fz and akey:
                    fuzzy_defaults[akey] = fz[1]
                leftovers.append(unit)
                if akey and not search_id:
                    self.store.record_failed_attempt(akey)
                if partial:
                    self.ui.say(f"      partially imported — remaining files "
                                f"queued for resolution")
                else:
                    self.ui.say(f"      no confident match — queued for resolution")
                if not read_tags(unit.files[0]):
                    self.ui.say("      (untagged files: acoustic fingerprinting may be "
                                "rate-limited — [i] then 'enter Id' with a MusicBrainz "
                                "URL works best)")
            else:
                added = self._record_import(unit, t0)
                if added:
                    self._attach_lrc(added, lrc_map)
                    self._cleanup_unit_dir(unit, salvage_dir=Path(added[0]["path"]))
                else:
                    self.ui.say("      WARNING import succeeded but the album could not "
                                "be identified in the beets db — companions kept in "
                                "staging for safety")
        return leftovers, fuzzy_defaults

    def _dedupe_against_library(self, unit: Unit, mbid: str) -> bool:
        """A re-staged album whose MusicBrainz match is already in the library:
        remove content-identical staged duplicates (beets quiet mode would just
        skip them as duplicates, stranding them in staging forever). Returns
        True if the whole unit was resolved this way."""
        existing = self.runner.album_by_mbid(mbid)
        if not existing:
            return False
        items = self.runner.items_for_album(existing["id"])
        # discard None keys: an unreadable file must never "match" another
        key_to_lib = {k: Path(it["path"]) for it in items
                      if Path(it["path"]).exists()
                      if (k := track_key(Path(it["path"]))) is not None}
        dups = [(f, key_to_lib[k]) for f in unit.audio_left()
                if (k := unit.keys.get(f) or track_key(f)) is not None
                and k in key_to_lib]
        for f, lib_file in dups:
            self._adopt_lrc(f, lib_file)
            f.unlink()
        if dups:
            self.ui.say(f"      {len(dups)} file(s) already in the library "
                        f"(content-identical) — staged duplicates removed")
            self.bump("replay_dedup", len(dups))
        if not unit.audio_left():
            self._cleanup_unit_dir(unit, salvage_dir=Path(existing["path"]))
            return True
        return False

    @staticmethod
    def _adopt_lrc(staged_audio: Path, lib_audio: Path):
        """The staged audio is a duplicate about to be removed — but its .lrc
        sidecar may be new. Give it to the library copy if that copy has none;
        otherwise leave it in the unit dir for the salvage sweep."""
        lrc = staged_audio.with_suffix(".lrc")
        if lrc.exists():
            dst = lib_audio.with_suffix(".lrc")
            if not dst.exists():
                shutil.move(str(lrc), dst)

    def _record_import(self, unit: Unit, since: datetime) -> list[dict]:
        """Record every album beets created from this unit. One unit can yield
        several albums (e.g. beets' 'Group albums' in an interactive session),
        so each album's decision entry derives its track keys from the files it
        actually received — content keys are path-independent, so a future
        re-stage of just that album finds its own correct entry."""
        added = self.runner.albums_added_since(since)
        # same-second window can over-include a previous unit's albums
        added = [a for a in added if a["id"] not in self.seen_album_ids]
        self.seen_album_ids.update(a["id"] for a in added)
        for album in added:
            items = self.runner.items_for_album(album["id"])
            keys = list(filter(None, (track_key(Path(it["path"])) for it in items
                                      if Path(it["path"]).exists())))
            if keys and album["mb_albumid"]:
                self.store.set_album(
                    album_key(keys), action="mbid", mbid=album["mb_albumid"],
                    track_keys=keys, artist=album["albumartist"],
                    album=album["album"], year=album["year"])
            elif keys:
                # interactive "Use as-is": no MusicBrainz id — replay as a
                # manual placement so re-staging never asks again
                self.store.set_album(
                    album_key(keys), action="asis", track_keys=keys,
                    artist=album["albumartist"], album=album["album"],
                    year=album["year"])
            self.imported_albums.append(album)
            self.ui.say(f"      imported: {album['albumartist']} — [{album['year']}] {album['album']}")
            self.bump("imported")
        return added

    # --- companions ---

    def _collect_lrc_map(self, unit: Unit) -> list[dict]:
        out = []
        for f in unit.files:
            lrc = f.with_suffix(".lrc")
            if lrc.exists():
                tags = read_tags(f)
                out.append({
                    "lrc": lrc,
                    "disc": parse_intlike(tags.get("discnumber", "")) or 1,
                    "track": parse_intlike(tags.get("tracknumber", "")),
                    "stem": f.stem,
                })
        return out

    def _attach_lrc(self, albums: list[dict], lrc_map: list[dict]):
        if not lrc_map or not albums:
            return
        items = []
        for album in albums:
            items.extend(self.runner.items_for_album(album["id"]))
        attached = 0
        for entry in lrc_map:
            candidates = [it for it in items
                          if it["track"] == entry["track"]
                          and max(it["disc"], 1) == entry["disc"]]
            if not candidates:
                # missing track tags (track=0): match by title in the old stem
                candidates = [it for it in items
                              if it["title"] and it["title"].lower() in entry["stem"].lower()]
            if len(candidates) > 1:
                # several albums from one session: disambiguate by title
                by_title = [it for it in candidates
                            if it["title"] and it["title"].lower() in entry["stem"].lower()]
                candidates = by_title or candidates
            if candidates and entry["lrc"].exists():
                dst = Path(candidates[0]["path"]).with_suffix(".lrc")
                if dst.exists():
                    continue  # never destroy an already-attached .lrc
                shutil.copy2(entry["lrc"], dst)
                entry["lrc"].unlink()  # leftovers in the unit dir = unattached
                attached += 1
        if attached:
            self.ui.say(f"      lyrics: {attached} .lrc file(s) attached")
            self.bump("lrc_attached", attached)

    def _cleanup_unit_dir(self, unit: Unit, salvage_dir: Path | None = None):
        """After a successful import/placement, the unit dir holds only
        leftovers. Remove it — but first salvage anything a librarian would
        regret losing (unmatched .lrc, scans/artwork, booklets, cue sheets)
        into the album's library directory."""
        if unit.dir == self.staging or self.args.dry_run:
            return
        if unit.audio_left():
            return
        salvageable = [f for f in sorted(unit.dir.rglob("*"))
                       if f.is_file() and f.suffix.lower() in (COMPANION | IMAGES
                                                               | KEEP_UNTIL_RESOLVED)]
        if salvageable:
            if not (salvage_dir and salvage_dir.is_dir()):
                # no valid destination: refuse to destroy companions
                self.ui.say(f"      companions kept in staging (no album dir to "
                            f"salvage into): {unit.dir.relative_to(self.staging)}")
                return
            # Hash images already in the album dir (beets' fetchart cover, etc.)
            # so the rip's own art is not salvaged as a duplicate. This is what
            # otherwise produced 'cover (1).jpg' / WMP-thumbnail clutter.
            existing_img_hashes = {self._file_sha1(p) for p in salvage_dir.iterdir()
                                   if p.is_file() and p.suffix.lower() in IMAGES}
            album_audio_stems = " | ".join(
                p.stem.lower() for p in salvage_dir.iterdir()
                if p.is_file() and p.suffix.lower() in ALL_AUDIO)
            for f in salvageable:
                if f.suffix.lower() in IMAGES:
                    if _is_thumbnail_junk(f.name):
                        continue
                    if self._file_sha1(f) in existing_img_hashes:
                        continue  # identical art already present
                    existing_img_hashes.add(self._file_sha1(f))
                if f.suffix.lower() in COMPANION:
                    # a lyric that names no track of THIS album is junk from
                    # another release riding along in the unit dir — salvaging
                    # it would pollute the album folder forever
                    stem = f.stem.strip().lower()
                    candidates = {stem,
                                  re.sub(r"^\d+[\s.\-]*", "", stem).strip(),
                                  re.sub(r"^.*? - ", "", stem).strip()}
                    if not any(c and c in album_audio_stems for c in candidates):
                        continue
                shutil.move(str(f), unique_path(salvage_dir / f.name))
        shutil.rmtree(unit.dir, ignore_errors=True)

    @staticmethod
    def _file_sha1(p: Path) -> str:
        h = hashlib.sha1()
        try:
            with open(p, "rb") as f:
                while chunk := f.read(1 << 20):
                    h.update(chunk)
        except OSError:
            return ""
        return h.hexdigest()

    # --- phase 7: interactive resolution ---

    def phase_resolve(self, leftovers: list[Unit], fuzzy_defaults: dict):
        self.ui.head("Phase 6/8 · Resolve unmatched units")
        if not leftovers:
            self.ui.say("  nothing left to resolve")
            return
        for unit in leftovers:
            rel = unit.dir.relative_to(self.staging) if unit.dir != self.staging else Path("<staging root>")
            files = unit.audio_left()
            if not files:
                continue
            if any(f in self.held for f in unit.files):
                self.ui.say(f"\n  ▸ {rel} — held back until its file problems are resolved")
                continue
            tags = read_tags(files[0])
            hint = " / ".join(filter(None, [tags.get("albumartist") or tags.get("artist", ""),
                                            tags.get("album", "")]))
            fz = fuzzy_defaults.get(unit.key or "", None)
            self.ui.say(f"\n  ▸ {rel} — {len(files)} file(s)" + (f"  [{hint}]" if hint else ""))
            if fz:
                self.ui.say(f"    looks like previously decided: {fz.get('artist', '')} — {fz.get('album', '')}")
            mp3s = [f for f in files if f.suffix.lower() == ".mp3"]
            if mp3s:
                unknown = [f for f in mp3s
                           if not self.store.track(unit.keys.get(f) or "").get("allowed_mp3")]
                if unknown:
                    self.ui.say(f"    note: contains {len(mp3s)} MP3 file(s) (FLAC-first library)")
            if unit.loose:
                # beets on the staging root would import every other unit too
                menu = {"m": "manual placement", "s": "skip (leave in staging)",
                        "d": "delete"}
                default = "m" if fz else "s"
            else:
                menu = {"i": "interactive beets import", "m": "manual placement",
                        "s": "skip (leave in staging)", "d": "delete"}
                default = "m" if fz else "i"
            try:
                choice = self.ui.ask("    how should this be handled?", menu,
                                     default, context=str(unit.dir))
            except Deferred:
                continue
            if choice == "s":
                self.bump("skipped")
                continue
            if choice == "d":
                try:
                    sure = self.ui.ask(f"    really delete {rel}?",
                                       {"y": "yes", "n": "no"}, "n", context=str(unit.dir))
                except Deferred:
                    continue
                if sure == "y" and not self.args.dry_run:
                    if unit.loose:
                        for f in files:
                            f.unlink()
                    else:
                        shutil.rmtree(unit.dir)
                    self.bump("deleted_units")
                continue
            if choice == "i":
                lrc_map = self._collect_lrc_map(unit)
                t0 = datetime.now().replace(microsecond=0)
                self.runner.interactive_import(unit.dir)
                added = self._record_import(unit, t0)
                if not unit.audio_left():
                    if added:
                        self._attach_lrc(added, lrc_map)
                        self._cleanup_unit_dir(unit, salvage_dir=Path(added[0]["path"]))
                    else:
                        # singleton/'as Tracks' import: audio moved but no album
                        # row exists — never rmtree blind; companions stay put
                        self.ui.say("      imported without an album entry "
                                    "('as Tracks'?) — companions kept in staging")
                    for f in unit.files:
                        if f.suffix.lower() == ".mp3":
                            k = unit.keys.get(f)
                            if k:
                                self.store.set_track(k, allowed_mp3=True)
                else:
                    self._attach_lrc(added, lrc_map)
                    self.ui.say("      still unresolved — staying in staging")
                    self.bump("skipped")
                continue
            # manual placement
            default_artist = (fz or {}).get("artist") or tags.get("albumartist") \
                or tags.get("artist") or (unit.dir.name if not unit.loose else "")
            canon = self.store.canonical_artist(default_artist)
            if canon:
                default_artist = canon
            else:
                suspicion = detect(default_artist, self.known_artists(),
                                   self.confirmed_artists())
                if suspicion and not suspicion.default_keep:
                    default_artist = suspicion.suggestion
            default_album = (fz or {}).get("album") or tags.get("album") \
                or (unit.dir.name if not unit.loose else "")
            default_year = ((fz or {}).get("year") or tags.get("originaldate")
                            or tags.get("date") or "")[:4]
            m = re.search(r"(19|20)\d\d", unit.dir.name)
            if not default_year and m:
                default_year = m.group(0)
            try:
                artist = self.ui.ask_text("    artist", default_artist, context=str(unit.dir))
                albumn = self.ui.ask_text("    album", default_album, context=str(unit.dir))
                year = self.ui.ask_text("    year (blank = none)", default_year,
                                        context=str(unit.dir))
            except Deferred:
                continue
            self._manual_place(unit, artist, albumn, year, remember=True)
            for f in unit.files:
                if f.suffix.lower() == ".mp3":
                    k = unit.keys.get(f)
                    if k:
                        self.store.set_track(k, allowed_mp3=True)

    def _manual_place(self, unit: Unit, artist: str, album: str, year: str,
                      remember: bool, replay: bool = False):
        prefix = f"[{year}] " if year else ""
        target = self.library / sanitize(artist) / f"{prefix}{sanitize(album)}"
        files = unit.audio_left()
        if self.args.dry_run:
            self.ui.say(f"    would move {len(files)} file(s) -> {target.relative_to(self.library)}")
            return
        if target.exists() and any(f.suffix.lower() in ALL_AUDIO for f in target.iterdir()):
            if replay:
                # Re-staged copy of an album that is already in the library:
                # prove duplication by content key and discard the duplicates —
                # the whole point of replay is to be hands-free.
                key_to_lib = {k: f for f in target.iterdir()
                              if f.is_file() and f.suffix.lower() in ALL_AUDIO
                              if (k := track_key(f)) is not None}
                dup = [(f, key_to_lib[k]) for f in files
                       if (k := unit.keys.get(f) or track_key(f)) is not None
                       and k in key_to_lib]
                for f, lib_file in dup:
                    self._adopt_lrc(f, lib_file)
                    f.unlink()
                if dup:
                    self.ui.say(f"    {len(dup)} file(s) already in the library "
                                f"(content-identical) — staged duplicates removed")
                    self.bump("replay_dedup", len(dup))
                files = unit.audio_left()
                if not files:
                    self._cleanup_unit_dir(unit, salvage_dir=target)
                    return
                # remaining files are new tracks of a known album: merge quietly
            else:
                try:
                    merge = self.ui.ask(
                        f"    target '{target.relative_to(self.library)}' already has audio. Merge into it?",
                        {"y": "merge", "n": "cancel (leave in staging)"}, "n",
                        context=str(unit.dir))
                except Deferred:
                    return
                if merge != "y":
                    self.bump("skipped")
                    return
        target.mkdir(parents=True, exist_ok=True)
        # read every file's tags ONCE, before anything moves
        all_tags = {f: read_tags(f) for f in sorted(files)}
        discs = {parse_intlike(t.get("discnumber", "")) or 1 for t in all_tags.values()}
        multidisc = len(discs) > 1
        # keys of the files THIS placement moves — a partial beets import may
        # have taken other unit files already, and the remembered decision must
        # not claim those (computed pre-move; keys are content-based)
        placed_keys = [k for f in all_tags
                       if (k := unit.keys.get(f) or track_key(f)) is not None]
        moved = 0
        for f, tags in all_tags.items():
            track = parse_intlike(tags.get("tracknumber", ""))
            disc = parse_intlike(tags.get("discnumber", "")) or 1
            title = tags.get("title") or f.stem
            if track:
                num = f"{disc}{track:02d} - " if multidisc else f"{track:02d} - "
            else:
                num = ""
            dst = target / f"{num}{sanitize(title)}{f.suffix.lower()}"
            if dst.exists():
                # A name collision inside an album is a duplicate until proven
                # otherwise. Same audio: drop the staged copy. Different audio:
                # keep both, but say so — silent ' (1)' files are how phantom
                # duplicates used to accumulate.
                fk = unit.keys.get(f) or track_key(f)
                if fk is not None and track_key(dst) == fk:
                    self._adopt_lrc(f, dst)
                    f.unlink()
                    self.ui.say(f"      already present (content-identical): "
                                f"{dst.name} — staged copy dropped")
                    self.bump("place_dedup")
                    continue
                dst = unique_path(dst)
                self.ui.say(f"      WARNING: '{dst.name}': name collision with "
                            f"DIFFERENT audio — kept both, review the album")
            lrc = f.with_suffix(".lrc")
            shutil.move(str(f), dst)
            if lrc.exists():
                shutil.move(str(lrc), unique_path(dst.with_suffix(".lrc")))
            self._fill_missing_tags(dst, artist, album, year, title, track, disc,
                                    multidisc)
            moved += 1
        # images, booklets, cue sheets, unmatched lyrics — salvage recursively
        self._cleanup_unit_dir(unit, salvage_dir=target)
        # manual placements bypass beets and so never reach phase_post: settle
        # the cover here with the same policy (no MBID, so embedded art or keep)
        apply_cover_policy(target)
        normalize_album_covers(target)
        self.ui.say(f"    placed {moved} file(s) -> {target.relative_to(self.library)}")
        self.bump("manual_placed")
        self.placed_dirs.append(target)
        if remember and placed_keys:
            self.store.set_album(album_key(placed_keys), action="asis",
                                 track_keys=placed_keys,
                                 artist=artist, album=album, year=year)

    @staticmethod
    def _fill_missing_tags(path: Path, artist: str, album: str, year: str,
                           title: str, track: int, disc: int, multidisc: bool):
        """Manual placements bypass beets, so the user's typed answers would
        otherwise live only in the directory name. Write them into the files —
        but never overwrite an existing tag, except albumartist: the typed
        artist IS the canonical decision (it names the folder), and a raw
        multi-artist credit left in the tag shows up as a separate artist in
        every tag-driven player."""
        try:
            import mutagen
            audio = mutagen.File(path, easy=True)
            if audio is None:
                return
            if audio.tags is None:
                audio.add_tags()
            def put(key, value):
                if value and not audio.tags.get(key):
                    audio.tags[key] = [str(value)]
            if artist:
                for stray in ("album artist", "album_artist", "albumartists",
                              "album_artists"):
                    if stray in audio.tags:
                        del audio.tags[stray]
                audio.tags["albumartist"] = [artist]
            put("artist", artist)
            put("album", album)
            put("date", year)
            put("title", title)
            if track:
                put("tracknumber", track)
            if multidisc and disc:
                put("discnumber", disc)
            audio.save()
        except Exception:
            pass  # tags are a courtesy; never fail a placement over them

    # --- phase 8: albumartist normalization ---

    def phase_normalize(self):
        self.ui.head("Phase 7/8 · Albumartist normalization (device sanity)")
        # Sweep the whole beets db, not just this run's imports: a normalization
        # deferred in --auto mode must resurface on the next interactive run.
        albums = [] if self.args.dry_run else self.runner.all_albums()
        if not albums:
            self.ui.say("  no albums in beets db")
            return
        known = self.known_artists()
        confirmed = self.confirmed_artists()
        for album in albums:
            aa = album["albumartist"]
            canon = self.store.canonical_artist(aa)
            if canon is not None:
                if canon != aa:
                    self._apply_albumartist(album, canon)
                continue
            suspicion = detect(aa, known, confirmed)
            if not suspicion:
                continue
            # Auto-primary policy: apply silently when the suggestion is
            # corroborated by evidence — the credit's lead is the tracks'
            # COMPOSER (classical: file under the composer's sort name), or a
            # split part is an artist already in the library. Uncorroborated
            # credits (e.g. 'Simon & Garfunkel') still ask, once ever.
            corroborated = self._corroborated_primary(album, suspicion, known)
            if corroborated is not None:
                auto_value, reason = corroborated
                if self._apply_albumartist(album, auto_value):
                    self.store.set_canonical_artist(aa, auto_value)
                    self.ui.say(f"    (auto: {reason})")
                continue
            # suggestion first (library-spelled), then the other split parts
            options = [suspicion.suggestion] + [
                p for p in suspicion.parts if p.lower() != suspicion.suggestion.lower()]
            options = options[:4]
            choices = {str(i): f"use '{part}'" for i, part in enumerate(options, 1)}
            choices["k"] = "keep as-is"
            choices["c"] = "custom"
            default = "k" if suspicion.default_keep else "1"
            try:
                choice = self.ui.ask(
                    f"  '{aa}' ({album['album']}) looks like multiple artists "
                    f"(separator: {suspicion.separator}).\n"
                    f"  Devices will list it as a separate artist. Canonical primary?",
                    choices, default, context=aa)
            except Deferred:
                continue
            if choice == "k":
                self.store.set_canonical_artist(aa, aa)
                continue
            if choice == "c":
                try:
                    value = self.ui.ask_text("  canonical artist", suspicion.suggestion,
                                             context=aa)
                except Deferred:
                    continue
            else:
                value = options[int(choice) - 1]
            # only remember the mapping once it has actually been applied
            if self._apply_albumartist(album, value):
                self.store.set_canonical_artist(aa, value)

    def _corroborated_primary(self, album: dict, suspicion, known: set[str]) \
            -> tuple[str, str] | None:
        """Evidence that makes a primary-artist split safe to auto-apply.

        Classical: the credit's lead segment is the tracks' COMPOSER tag —
        canonicalize to the composer's sort name ('Bach, Johann Sebastian').
        This applies even to comma credits ('Johann Sebastian Bach, Glenn
        Gould'): the composer tag is precisely the evidence that makes a comma
        split safe. Known artist: a split part already exists in the library
        (NOT applied to comma credits — names like 'Tyler, the Creator')."""
        composers, aa_sort = self.runner.album_composer_info(album["id"])
        lead = suspicion.parts[0]
        for comp in composers:
            if fold(comp) == fold(lead):
                value = lead
                if aa_sort:
                    if ";" in aa_sort:
                        cand = re.split(r"\s*;\s*", aa_sort)[0].strip()
                    else:
                        # comma-joined sort credit: 'Bach, Johann Sebastian,
                        # Gould, Glenn' — sort names are 'Surname, Given' pairs
                        cand = ", ".join(s.strip() for s in aa_sort.split(",")[:2])
                    # accept only if it is a word-permutation of the composer
                    if sorted(fold(cand).replace(",", " ").split()) == \
                       sorted(fold(lead).split()):
                        value = cand
                return value, f"credit lead '{lead}' is the composer tag"
        if suspicion.default_keep:
            return None
        known_folded = {fold(a) for a in known}
        for part in suspicion.parts:
            if fold(part) in known_folded:
                return suspicion.suggestion, f"'{suspicion.suggestion}' already in library"
        return None

    def _apply_albumartist(self, album: dict, value: str) -> bool:
        if self.args.dry_run:
            self.ui.say(f"  would set albumartist: '{album['albumartist']}' -> '{value}'")
            return False
        old_dir = Path(album["path"])
        proc = self.runner.set_albumartist(album["id"], value)
        if proc.returncode != 0:
            self.ui.say(f"  ERROR beets modify failed for '{album['album']}' "
                        f"(rc={proc.returncode}) — not recording the mapping")
            for line in (proc.stderr or "").strip().splitlines()[-2:]:
                self.ui.say(f"    {line}")
            return False
        # beets moved the audio it tracks; companions (.lrc, salvaged art,
        # booklets) it knows nothing about would be stranded in the old dir
        fields = self.runner.album_fields(album["id"])
        new_dir = Path(fields["path"]) if fields else None
        if new_dir and new_dir != old_dir and old_dir.is_dir() and new_dir.is_dir():
            for f in sorted(old_dir.rglob("*")):
                if f.is_file():
                    shutil.move(str(f), unique_path(new_dir / f.name))
            # emptied subdirs bottom-up, then the album dir, then the artist dir
            for d in sorted((p for p in old_dir.rglob("*") if p.is_dir()),
                            reverse=True):
                try:
                    d.rmdir()
                except OSError:
                    pass
            for d in (old_dir, old_dir.parent):
                try:
                    d.rmdir()
                except OSError:
                    break
        if new_dir:
            album["path"] = str(new_dir)
        self.ui.say(f"  albumartist: '{album['albumartist']}' -> '{value}' "
                    f"({album['album']}) — files re-pathed, track artists preserved")
        self.bump("normalized")
        return True

    # --- tag rules: genre map + one album artist ---

    def _tag_scope(self) -> list[Path]:
        """Files the tag rules look at: the whole library with --retag, otherwise
        only what this run brought in."""
        if self.args.retag:
            roots = [self.library]
        else:
            roots = list(self.placed_dirs)
            for album in self.imported_albums:
                fields = self.runner.album_fields(album["id"])
                roots.append(Path(fields["path"]) if fields else Path(album["path"]))
        skip = {self.staging.name, ".music-tools"}
        files = []
        for root in roots:
            if not root.is_dir():
                continue
            for f in root.rglob("*"):
                if (f.suffix.lower() in (".flac", ".mp3") and f.is_file()
                        and not skip & set(f.relative_to(self.library).parts)):
                    files.append(f)
        return sorted(set(files))

    def phase_tags(self):
        self.ui.head("Tag rules · genre map, single album artist, artist aliases")
        files = self._tag_scope()
        if not files:
            self.ui.say("  nothing to check")
            return
        lookup = self.store.canonical_genres

        # joined-looking values without a stored answer: ask once per value
        undecided: dict[str, int] = {}
        for f in files:
            state = _tag_state(f)
            for value in (state[1] if state else []):
                if needs_decision(value, lookup):
                    undecided[value] = undecided.get(value, 0) + 1
        for value, count in sorted(undecided.items()):
            try:
                answer = self.ui.ask_text(
                    f"  genre '{value}' ({count} track(s)) looks like several genres "
                    f"in one.\n  Write as (separate with ';', empty line keeps the "
                    f"suggestion, '=' keeps it as-is)",
                    "; ".join(suggest(value)), context=f"genre '{value}'")
            except Deferred:
                continue
            genres = [value] if answer.strip() == "=" else answer.split(";")
            self.store.set_canonical_genres(value, genres)

        changed: dict[str, dict] = {}
        counts = {"genres": 0, "albumartists": 0, "artists": 0, "artist": 0}
        seen_pairs: dict[tuple, int] = {}
        alias_pairs: dict[tuple, int] = {}
        for f in files:
            plan = plan_retag(f, lookup, self.store.artist_alias)
            if not plan:
                continue
            for field_name, (old, new) in plan.items():
                counts[field_name] += 1
                if field_name == "artists":
                    for a, b in zip(old, [self.store.artist_alias(x) or x for x in old]):
                        if a != b:
                            alias_pairs[(a, b)] = alias_pairs.get((a, b), 0) + 1
                if field_name == "genres":
                    for value in old:
                        new_for = normalize_genres([value], lookup)
                        if new_for != [value]:
                            seen_pairs[(value, tuple(new_for))] = \
                                seen_pairs.get((value, tuple(new_for)), 0) + 1
            if self.args.dry_run:
                continue
            if apply_retag(f, plan):
                changed[str(f)] = {k: v[1] for k, v in plan.items()}
            else:
                self.ui.say(f"  WARNING could not write tags: {f}")
        verb = "would change" if self.args.dry_run else "changed"
        for (old, new), n in sorted(seen_pairs.items(), key=lambda x: -x[1]):
            shown = "; ".join(new) if new else "(removed)"
            self.ui.say(f"  genre {old!r} -> {shown}  [{n} track(s)]")
        for (old, new), n in sorted(alias_pairs.items(), key=lambda x: -x[1]):
            self.ui.say(f"  artist {old!r} -> {new}  [{n} track(s)]")
        self.ui.say(f"  {verb} genres on {counts['genres']} file(s), "
                    f"album artists on {counts['albumartists']} file(s), "
                    f"track artists on {max(counts['artists'], counts['artist'])} file(s), "
                    f"of {len(files)} checked")
        if changed:
            synced = self.runner.sync_tags(changed)
            self.ui.say(f"  beets db updated for {synced} tracked file(s)")
            self.bump("retagged", len(changed))

    # --- phase 9: post-check + sync ---

    def phase_post(self):
        self.ui.head("Phase 8/8 · Post-checks")
        bad = []
        cover_fixes = 0
        for album in self.imported_albums:
            # normalization may have re-pathed the album since import
            fields = self.runner.album_fields(album["id"])
            apath = Path(fields["path"]) if fields else Path(album["path"])
            if not apath.exists():
                continue
            for f in apath.rglob("*"):
                if f.suffix.lower() == ".flac" and sniff(f) not in ("flac",):
                    bad.append(f)
            # cover-source policy: embedded art wins -> cover.jpg; else fetch
            # from the Cover Art Archive by MBID and embed it back into tracks;
            # else keep whatever fetchart left. Then dedupe + drop WMP junk +
            # .jpeg->.jpg + progressive->baseline so Rockbox/PictureFlow can read it.
            if not self.args.dry_run:
                mbid = fields.get("mb_albumid") if fields else None
                if apply_cover_policy(apath, mbid=mbid) != "kept":
                    cover_fixes += 1
                cover_fixes += normalize_album_covers(apath)
        if bad:
            for f in bad:
                self.ui.say(f"  WARNING bad flac after import: {f}")
        else:
            self.ui.say(f"  verified {len(self.imported_albums)} imported album(s)")
        if cover_fixes:
            self.ui.say(f"  normalized cover art: {cover_fixes} change(s)")

    def phase_lyrics(self):
        if self.args.dry_run or not self.imported_albums:
            return
        written = 0
        for album in self.imported_albums:
            fields = self.runner.album_fields(album["id"])
            if not fields:
                continue
            apath = Path(fields["path"])
            if not apath.exists():
                continue
            for p in sorted(apath.rglob("*")):
                if p.suffix.lower() not in (".flac", ".mp3"):
                    continue
                lrc_path = p.with_suffix(".lrc")
                if lrc_path.exists():
                    continue
                lyrics = _fetch_lrclib(p)
                if lyrics:
                    lrc_path.write_text(lyrics, encoding="utf-8")
                    written += 1
        if written:
            self.ui.say(f"  wrote {written} .lrc sidecar file(s)")
            self.bump("lrc_written", written)

    def phase_sync(self):
        if not self.mp3_target or self.args.dry_run:
            return
        if not (self.args.sync or self.auto_sync):
            return
        self.ui.head("MP3 mirror sync")
        cmd = [sys.executable, str(REPO_ROOT / "flac_mp3_sync" / "sync.py"),
               str(self.library), str(Path(self.mp3_target).expanduser()),
               "--bitrate", self.bitrate, "--jobs", str(self.jobs)]
        subprocess.run(cmd)

    # --- driver ---

    def run(self) -> int:
        if not self.args.retag and not self.staging.is_dir():
            print(f"Error: staging '{self.staging}' is not a directory")
            return 1
        mode = "DRY RUN" if self.args.dry_run else ("AUTO" if self.args.auto else "interactive")
        self.ui.say(f"intake · library={self.library} · staging={self.staging} · mode={mode}")

        self._acquire_lock()
        if self.args.retag:
            # library-wide tag sweep only; staging is left alone
            try:
                self.phase_tags()
            finally:
                self._release_lock()
            if self.store.mutations:
                self.ui.say(f"  {self.store.mutations} decision(s) saved to {self.store.path}")
            if self.ui.deferred:
                self.ui.say(f"\n  deferred ({len(self.ui.deferred)}) — run interactively to resolve:")
                for d in dict.fromkeys(self.ui.deferred):
                    self.ui.say(f"    - {d}")
                return 2
            return 0
        try:
            self.phase_strip()
            self.phase_validate()
            self.phase_corruption()
            units = self.phase_group()
            if units:
                leftovers, fuzzy = self.phase_import(units)
                self.phase_resolve(leftovers, fuzzy)
            # normalization sweeps the whole beets db: deferred questions from
            # earlier --auto runs must resurface even when staging is empty
            self.phase_normalize()
            self.phase_tags()
            self.phase_post()
            self.phase_lyrics()
            self.phase_sync()
        finally:
            # importing the last album can prune the emptied staging root with it
            if not self.args.dry_run:
                self.staging.mkdir(exist_ok=True)
            self._release_lock()

        self.ui.head("Summary")
        for k in sorted(self.stats):
            self.ui.say(f"  {k:16s} {self.stats[k]}")
        if self.store.mutations:
            self.ui.say(f"  {'remembered':16s} {self.store.mutations} decision(s) saved to "
                        f"{self.store.path}")
        exit_code = 0
        if self.ui.deferred:
            self.ui.say(f"\n  deferred ({len(self.ui.deferred)}) — run interactively to resolve:")
            for d in dict.fromkeys(self.ui.deferred):
                self.ui.say(f"    - {d}")
            exit_code = 2
        leftover = [f for f in self.staging.rglob("*")
                    if f.is_file() and f.suffix.lower() in ALL_AUDIO
                    and QUARANTINE not in f.relative_to(self.staging).parts]
        if leftover:
            self.ui.say(f"\n  staging still holds {len(leftover)} audio file(s) "
                        f"(skipped/held) — they will be revisited next run")
            exit_code = 2
        companions = [f for f in self.staging.rglob("*")
                      if f.is_file() and f.suffix.lower() in (COMPANION | IMAGES
                                                              | KEEP_UNTIL_RESOLVED)
                      and QUARANTINE not in f.relative_to(self.staging).parts]
        if companions and not leftover:
            self.ui.say(f"\n  staging holds {len(companions)} companion file(s) "
                        f"with no audio (lyrics/art/booklets) — review manually:")
            for f in companions[:10]:
                self.ui.say(f"    - {f.relative_to(self.staging)}")
        return exit_code

    def _acquire_lock(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w") as f:
                    f.write(str(os.getpid()))
                return
            except FileExistsError:
                try:
                    pid = int(self.lock_path.read_text().strip())
                except (ValueError, OSError):
                    pid = None
                if pid is not None:
                    try:
                        os.kill(pid, 0)
                        alive = True
                    except ProcessLookupError:
                        alive = False  # genuinely stale
                    except PermissionError:
                        alive = True   # exists but isn't ours: definitely held
                    if alive:
                        raise SystemExit(
                            f"another intake run (pid {pid}) holds {self.lock_path}")
                if attempt == 0:
                    # second O_EXCL attempt closes the unlink/create race window
                    self.lock_path.unlink(missing_ok=True)
        raise SystemExit(f"could not acquire {self.lock_path}")

    def _release_lock(self):
        self.lock_path.unlink(missing_ok=True)


# ----------------------------------------------------------------------- cli

def load_config(path: Path | None) -> dict:
    candidates = [path] if path else [Path("intake.toml"), REPO_ROOT / "intake.toml"]
    for c in candidates:
        if c and c.is_file():
            with open(c, "rb") as f:
                return tomllib.load(f)
    raise SystemExit(
        "No intake.toml found. Copy intake/config.example.toml to intake.toml "
        "and set your paths (or pass --config).")


def main():
    parser = argparse.ArgumentParser(description="Process everything in _Staging.")
    parser.add_argument("--config", type=Path, help="path to intake.toml")
    parser.add_argument("--auto", action="store_true",
                        help="non-interactive: apply stored decisions, defer questions")
    parser.add_argument("--dry-run", action="store_true", help="report only")
    parser.add_argument("--sync", action="store_true", help="run MP3 mirror sync at the end")
    parser.add_argument("--retag", action="store_true",
                        help="only apply the tag rules (genre map, single album artist) "
                             "to the whole library; staging is not touched")
    args = parser.parse_args()

    cfg = load_config(args.config)
    pipeline = Pipeline(cfg, args)
    sys.exit(pipeline.run())


if __name__ == "__main__":
    main()

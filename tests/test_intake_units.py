"""Unit tests for the intake pipeline's pure logic."""

import json
import os
import struct
import sys
import subprocess
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "intake"))

import audio_keys
from artist_normalizer import detect
from decision_store import DecisionStore
from intake import sniff, repair_flac, discover_units, sanitize, DISC_DIR_RE


# ----------------------------------------------------------- artist_normalizer

KNOWN = {"Bones", "Justice", "Linkin Park", "Night Lovell"}


@pytest.mark.parametrize("raw,expected", [
    ("Bones & cat soup", "Bones"),
    ("Bones & Eddy Baker", "Bones"),
    # suggestion uses the library's spelling, not the tag's casing
    ("BONES & Drew The Architect", "Bones"),
    ("Night Lovell feat. $uicideboy$", "Night Lovell"),
    ("Justice vs. Gambit", "Justice"),
    # library-known part wins over first-listed (album lives under Linkin Park)
    ("Jay-Z / Linkin Park", "Linkin Park"),
])
def test_collab_suggestion(raw, expected):
    s = detect(raw, KNOWN)
    assert s is not None, raw
    assert s.suggestion == expected
    assert not s.default_keep


def test_slash_inside_artist_name_splits_on_ampersand_first():
    s = detect("Bones & ghost/\\/ghoul", KNOWN)
    assert s is not None
    assert s.separator == "ampersand"
    assert s.suggestion == "Bones"


def test_plain_known_artist_never_flagged():
    assert detect("Bones", KNOWN) is None
    assert detect("bones", KNOWN) is None  # no separator -> never flagged


def test_confirmed_artist_with_separator_exempt():
    confirmed = {"tyler, the creator"}
    assert detect("Tyler, the Creator", KNOWN, confirmed) is None


def test_library_dir_does_not_self_exempt():
    """A folder created by an un-normalized import must NOT exempt its own
    albumartist from detection (the BONES & Eddy Baker regression)."""
    known = KNOWN | {"BONES & Eddy Baker"}
    s = detect("BONES & Eddy Baker", known, confirmed=set())
    assert s is not None
    assert s.suggestion == "BONES & Eddy Baker" or s.parts[0] == "BONES"


def test_comma_defaults_to_keep():
    s = detect("Robin Blaze, Masaaki Suzuki, Bach Collegium Japan", set())
    assert s is not None
    assert s.separator == "comma"
    assert s.default_keep  # classical credits: never auto-split


def test_known_part_preferred_over_first():
    s = detect("Unknown Guy & Bones", KNOWN)
    assert s.suggestion == "Bones"


def test_plain_artist_not_flagged():
    assert detect("Radiohead", set()) is None
    assert detect("", set()) is None


def test_feat_in_parens():
    s = detect("Artist A (feat. Artist B)", set())
    assert s is not None
    assert s.suggestion == "Artist A"


# ------------------------------------------------------------------ audio keys

def make_fake_mp3(path: Path, payload: bytes = b"\xff\xfb\x90\x00" + b"A" * 1000):
    """Minimal mp3-ish file with ID3v2 + payload + ID3v1."""
    body = payload
    tag_data = b"X" * 100
    id3v2 = b"ID3\x03\x00\x00" + bytes([0, 0, tag_data.__len__() >> 7, len(tag_data) & 0x7F]) + tag_data
    id3v1 = b"TAG" + b"\x00" * 125
    path.write_bytes(id3v2 + body + id3v1)


def test_mp3_key_survives_retag(tmp_path):
    a = tmp_path / "a.mp3"
    b = tmp_path / "b.mp3"
    payload = b"\xff\xfb\x90\x00" + os.urandom(2000)
    make_fake_mp3(a, payload)
    # b: same audio, different/absent tags
    b.write_bytes(payload)
    ka = audio_keys._mp3_stream_sha1(a)
    kb = audio_keys._mp3_stream_sha1(b)
    assert ka == kb


def test_mp3_key_differs_for_different_audio(tmp_path):
    a = tmp_path / "a.mp3"
    b = tmp_path / "b.mp3"
    make_fake_mp3(a, b"\xff\xfb\x90\x00" + b"A" * 500)
    make_fake_mp3(b, b"\xff\xfb\x90\x00" + b"B" * 500)
    assert audio_keys._mp3_stream_sha1(a) != audio_keys._mp3_stream_sha1(b)


def test_album_key_order_independent():
    k1 = audio_keys.album_key(["mp3:b", "flac:a"])
    k2 = audio_keys.album_key(["flac:a", "mp3:b"])
    assert k1 == k2


# -------------------------------------------------------------------- sniffing

def test_sniff_flac(tmp_path):
    p = tmp_path / "x.flac"
    p.write_bytes(b"fLaC" + b"\x00" * 100)
    assert sniff(p) == "flac"


def test_sniff_mp3_with_id3(tmp_path):
    p = tmp_path / "x.mp3"
    make_fake_mp3(p)
    assert sniff(p) == "mp3"


def test_sniff_mp3_bare_sync(tmp_path):
    p = tmp_path / "x.mp3"
    p.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 100)
    assert sniff(p) == "mp3"


def test_sniff_id3_prefixed_flac(tmp_path):
    """The Metallica Load case: ID3v2 block prepended to real FLAC data."""
    p = tmp_path / "x.flac"
    tag_data = b"X" * 47
    id3 = b"ID3\x03\x00\x00" + bytes([0, 0, 0, len(tag_data)]) + tag_data
    p.write_bytes(id3 + b"fLaC" + b"\x00" * 100)
    assert sniff(p) == "flac_id3"


def test_sniff_garbage(tmp_path):
    p = tmp_path / "x.flac"
    p.write_bytes(b"RIFF" + b"\x00" * 100)
    assert sniff(p) == "unknown"


# ------------------------------------------------------------- decision store

def test_store_roundtrip(tmp_path):
    s = DecisionStore(tmp_path / "d.json")
    s.set_track("mp3:abc", allowed_mp3=True)
    s.set_album("album:xyz", action="mbid", mbid="m-1",
                track_keys=["mp3:abc"], artist="X", album="Y", year="2020")
    s.set_canonical_artist("Bones & cat soup", "Bones")

    s2 = DecisionStore(tmp_path / "d.json")
    assert s2.track("mp3:abc")["allowed_mp3"] is True
    assert s2.album("album:xyz")["mbid"] == "m-1"
    assert s2.canonical_artist("bones & CAT soup".lower()) == "Bones"
    assert s2.canonical_artist("Bones & cat soup") == "Bones"


def test_store_fuzzy_album(tmp_path):
    s = DecisionStore(tmp_path / "d.json")
    keys = [f"flac:{i}" for i in range(10)]
    s.set_album("album:full", action="asis", track_keys=keys, artist="A", album="B")
    # 9 of 10 tracks re-staged
    hit = s.fuzzy_album(keys[:9])
    assert hit is not None
    assert hit[0] == "album:full"
    # only 3 of 10: no match
    assert s.fuzzy_album(keys[:3]) is None


def test_store_atomic_persists_each_mutation(tmp_path):
    path = tmp_path / "d.json"
    s = DecisionStore(path)
    s.set_track("k1", allowed_mp3=True)
    on_disk = json.loads(path.read_text())
    assert "k1" in on_disk["tracks"]


# ------------------------------------------------------------------- grouping

def touch_audio(p: Path):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"fLaC" + b"\x00" * 64)


def test_discover_units_merges_bare_disc_dirs(tmp_path):
    staging = tmp_path / "_Staging"
    touch_audio(staging / "Album X/CD1/01.flac")
    touch_audio(staging / "Album X/CD2/01.flac")
    touch_audio(staging / "Album Y/01.flac")
    units = discover_units(staging)
    dirs = sorted(u.dir.name for u in units)
    assert dirs == ["Album X", "Album Y"]
    x = next(u for u in units if u.dir.name == "Album X")
    assert len(x.files) == 2


def test_discover_units_named_disc_stays_separate(tmp_path):
    staging = tmp_path / "_Staging"
    touch_audio(staging / "Relapse/CD1/01.flac")
    touch_audio(staging / "Relapse/CD2 - Relapse Refill/01.flac")
    units = discover_units(staging)
    names = sorted(u.dir.name for u in units)
    assert names == ["CD2 - Relapse Refill", "Relapse"]


def test_discover_units_vinyl_dirs_merge(tmp_path):
    staging = tmp_path / "_Staging"
    touch_audio(staging / "PHM/12 Vinyl 01/01.flac")
    touch_audio(staging / "PHM/12 Vinyl 02/01.flac")
    units = discover_units(staging)
    assert [u.dir.name for u in units] == ["PHM"]


def test_discover_units_loose_files(tmp_path):
    staging = tmp_path / "_Staging"
    touch_audio(staging / "stray.flac")
    touch_audio(staging / "Album/01.flac")
    units = discover_units(staging)
    loose = [u for u in units if u.loose]
    assert len(loose) == 1
    assert loose[0].dir == staging


def test_discover_units_skips_quarantine(tmp_path):
    staging = tmp_path / "_Staging"
    touch_audio(staging / "_Corrupt/Album/01.flac")
    touch_audio(staging / "Album/01.flac")
    units = discover_units(staging)
    assert [u.dir.name for u in units] == ["Album"]


@pytest.mark.parametrize("name,matches", [
    ("CD1", True), ("CD 01", True), ("cd2", True), ("Disc 3", True),
    ("DISK10", True), ("12 Vinyl 01", True), ("LP 2", True),
    ("CD2 - Relapse Refill", False), ("Bonus CD", False), ("CD", False),
])
def test_disc_dir_regex(name, matches):
    assert bool(DISC_DIR_RE.match(name)) == matches


# ------------------------------------------------------------------- sanitize

@pytest.mark.parametrize("raw,ok", [
    ('AC/DC', "AC_DC"),
    ('What?', "What_"),
    ('trailing. ', "trailing"),
    ('', "_"),
])
def test_sanitize(raw, ok):
    assert sanitize(raw) == ok


# --------------------------------------------------- real-file flac keys (io)

FLAC_BIN = __import__("shutil").which("flac")


@pytest.mark.skipif(not FLAC_BIN, reason="flac CLI not installed")
def test_flac_key_survives_retag_real(tmp_path):
    import wave, math
    wav = tmp_path / "t.wav"
    with wave.open(str(wav), "w") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
        w.writeframes(struct.pack("<" + "h" * 8000,
                                  *[int(1000 * math.sin(i / 10)) for i in range(8000)]))
    f = tmp_path / "t.flac"
    subprocess.run([FLAC_BIN, "--silent", "-o", str(f), str(wav)], check=True)
    k1 = audio_keys.track_key(f)
    subprocess.run(["metaflac", "--set-tag=TITLE=Completely Different", str(f)], check=True)
    k2 = audio_keys.track_key(f)
    assert k1 == k2
    assert k1.startswith("flac:")


def _make_real_flac(tmp_path: Path) -> bytes:
    import wave, math
    wav = tmp_path / "t.wav"
    with wave.open(str(wav), "w") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
        w.writeframes(struct.pack("<" + "h" * 4000,
                                  *[int(900 * math.sin(i / 7)) for i in range(4000)]))
    f = tmp_path / "t.flac"
    subprocess.run([FLAC_BIN, "--silent", "-f", "-o", str(f), str(wav)], check=True)
    return f.read_bytes()


@pytest.mark.skipif(not FLAC_BIN, reason="flac CLI not installed")
def test_repair_flac_prepended_id3(tmp_path):
    clean = _make_real_flac(tmp_path)
    f = tmp_path / "t.flac"
    tag = b"Z" * 60
    id3 = b"ID3\x03\x00\x00" + bytes([0, 0, 0, len(tag)]) + tag
    f.write_bytes(id3 + clean)
    assert sniff(f) == "flac_id3"
    assert repair_flac(f)
    assert sniff(f) == "flac"
    assert f.read_bytes() == clean


@pytest.mark.skipif(not FLAC_BIN, reason="flac CLI not installed")
def test_repair_flac_full_wrapping(tmp_path):
    """The Metallica Load case: ID3v2 in front AND ID3v1 trailing."""
    clean = _make_real_flac(tmp_path)
    f = tmp_path / "t.flac"
    tag = b"\x00" * 700000  # big block like embedded art
    sz = len(tag)
    syncsafe = bytes([(sz >> 21) & 0x7F, (sz >> 14) & 0x7F, (sz >> 7) & 0x7F, sz & 0x7F])
    id3v2 = b"ID3\x03\x00\x00" + syncsafe + tag
    id3v1 = b"TAG" + b"\x00" * 125
    f.write_bytes(id3v2 + clean + id3v1)
    assert sniff(f) == "flac_id3"
    assert repair_flac(f)
    assert f.read_bytes() == clean
    assert subprocess.run([FLAC_BIN, "--test", "--silent", str(f)]).returncode == 0


@pytest.mark.skipif(not FLAC_BIN, reason="flac CLI not installed")
def test_repair_flac_trailing_id3v1_only(tmp_path):
    clean = _make_real_flac(tmp_path)
    f = tmp_path / "t.flac"
    f.write_bytes(clean + b"TAG" + b"\x01" * 125)
    assert sniff(f) == "flac"  # head looks fine
    assert repair_flac(f)
    assert f.read_bytes() == clean


@pytest.mark.skipif(not FLAC_BIN, reason="flac CLI not installed")
def test_repair_flac_clean_file_untouched(tmp_path):
    clean = _make_real_flac(tmp_path)
    f = tmp_path / "t.flac"
    f.write_bytes(clean)
    assert repair_flac(f) is False  # nothing to strip
    assert f.read_bytes() == clean


@pytest.mark.skipif(not FLAC_BIN, reason="flac CLI not installed")
def test_repair_flac_truncated_not_fixed(tmp_path):
    clean = _make_real_flac(tmp_path)
    f = tmp_path / "t.flac"
    f.write_bytes(clean[:len(clean) // 2] + b"TAG" + b"\x00" * 125)
    assert repair_flac(f) is False  # repair must not mask real corruption


def test_suggestion_uses_library_spelling():
    s = detect("BONES & Eddy Baker", {"Bones"}, set())
    assert s.suggestion == "Bones"


# ---------------------------------------------------------------- fold/unicode

from artist_normalizer import fold


def test_fold_unicode_hyphen_variants():
    assert fold("Wu‐Tang Clan") == fold("Wu-Tang Clan")  # U+2010 vs ASCII
    assert fold("Guns N’ Roses") == fold("Guns N' Roses")
    assert fold("BONES") == fold("bones")


def test_store_canonical_artist_folds(tmp_path):
    s = DecisionStore(tmp_path / "d.json")
    s.set_canonical_artist("Wu‐Tang Clan & Friend", "Wu‐Tang Clan")
    assert s.canonical_artist("Wu-Tang Clan & Friend") == "Wu‐Tang Clan"


def test_detect_known_matches_across_hyphen_variants():
    s = detect("Wu-Tang Clan & RZA", {"Wu‐Tang Clan"}, set())
    assert s is not None
    assert s.suggestion == "Wu‐Tang Clan"  # library spelling preferred


# ----------------------------------------------------- review-driven fixes

from intake import unique_path


def test_discover_units_disc_dir_at_staging_root(tmp_path):
    """_Staging/CD1 must not make the staging root itself a non-loose unit."""
    staging = tmp_path / "_Staging"
    touch_audio(staging / "CD1/01.flac")
    touch_audio(staging / "CD2/01.flac")
    touch_audio(staging / "Some Album/01.flac")
    units = discover_units(staging)
    assert all(u.dir != staging or u.loose for u in units)
    names = sorted(u.dir.name for u in units if not u.loose)
    assert names == ["CD1", "CD2", "Some Album"]


def test_unique_path(tmp_path):
    p = tmp_path / "x.flac"
    assert unique_path(p) == p
    p.write_bytes(b"a")
    p1 = unique_path(p)
    assert p1.name == "x (1).flac"
    p1.write_bytes(b"b")
    assert unique_path(p).name == "x (2).flac"


@pytest.mark.skipif(not FLAC_BIN, reason="flac CLI not installed")
def test_repair_flac_trailing_ape_with_header(tmp_path):
    """APEv2 tag with header (mp3tag layout): both header+footer must strip."""
    clean = _make_real_flac(tmp_path)
    f = tmp_path / "t.flac"
    def ape_block(is_header: bool, has_header_flag: bool) -> bytes:
        flags = (0x80000000 if has_header_flag else 0) | (0x20000000 if is_header else 0)
        return (b"APETAGEX" + (2000).to_bytes(4, "little") + (32).to_bytes(4, "little")
                + (0).to_bytes(4, "little") + flags.to_bytes(4, "little") + b"\x00" * 8)
    f.write_bytes(clean + ape_block(True, True) + ape_block(False, True))
    assert repair_flac(f)
    assert f.read_bytes() == clean


# ---------------------------------------------------------------- lrc adoption

from intake import Pipeline


def test_adopt_lrc_moves_to_library_copy(tmp_path):
    staged = tmp_path / "staged"; staged.mkdir()
    lib = tmp_path / "lib"; lib.mkdir()
    audio = staged / "01 - Song.flac"; audio.write_bytes(b"fLaC")
    (staged / "01 - Song.lrc").write_text("[00:01.00] hi")
    lib_audio = lib / "01 - Song Title.flac"; lib_audio.write_bytes(b"fLaC")
    Pipeline._adopt_lrc(audio, lib_audio)
    assert (lib / "01 - Song Title.lrc").read_text() == "[00:01.00] hi"
    assert not (staged / "01 - Song.lrc").exists()


def test_adopt_lrc_keeps_existing_library_lyrics(tmp_path):
    staged = tmp_path / "staged"; staged.mkdir()
    lib = tmp_path / "lib"; lib.mkdir()
    audio = staged / "a.flac"; audio.write_bytes(b"fLaC")
    (staged / "a.lrc").write_text("new")
    lib_audio = lib / "b.flac"; lib_audio.write_bytes(b"fLaC")
    (lib / "b.lrc").write_text("existing")
    Pipeline._adopt_lrc(audio, lib_audio)
    assert (lib / "b.lrc").read_text() == "existing"   # never overwritten
    assert (staged / "a.lrc").exists()                 # left for salvage sweep


# --------------------------------------------------------------- classical/fat

def test_sanitize_clamps_long_names_at_utf8_boundary():
    long = "Cantata, BWV 72: I. Coro «Alles nur nach Gottes Willen» " * 8
    out = sanitize(long)
    assert len(out.encode("utf-8")) <= 180
    out.encode("utf-8")  # must not raise (no split surrogates)
    assert sanitize("short") == "short"  # untouched


def test_detect_classical_credit_leads_with_composer():
    s = detect("Johann Sebastian Bach; Bach Collegium Japan, Masaaki Suzuki", set())
    assert s is not None
    assert s.separator == "semicolon"
    assert s.parts[0] == "Johann Sebastian Bach"
    assert not s.default_keep  # semicolon splits are actionable


@pytest.mark.skipif(not FLAC_BIN, reason="flac CLI not installed")
def test_manual_place_overwrites_raw_albumartist_credit(tmp_path):
    from mutagen.flac import FLAC
    f = tmp_path / "01 - x.flac"
    f.write_bytes(_make_real_flac(tmp_path))
    a = FLAC(f)
    a["ALBUMARTIST"] = ["Johann Sebastian Bach; Bach Collegium Japan; Masaaki Suzuki"]
    a["ALBUM ARTIST"] = ["Johann Sebastian Bach; Bach Collegium Japan; Masaaki Suzuki"]
    a["ALBUMARTISTS"] = ["Johann Sebastian Bach", "Bach Collegium Japan"]
    a["ALBUM_ARTIST"] = ["Johann Sebastian Bach; Bach Collegium Japan; Masaaki Suzuki"]
    a["ARTIST"] = ["Johann Sebastian Bach"]
    a.save()
    Pipeline._fill_missing_tags(f, "Bach, Johann Sebastian", "Cantatas", "2002",
                                "x", 1, 1, False)
    a = FLAC(f)
    assert a["albumartist"] == ["Bach, Johann Sebastian"]
    assert not {"album artist", "album_artist", "albumartists"} & set(a.keys())
    assert a["artist"] == ["Johann Sebastian Bach"]  # track credit untouched


@pytest.mark.skipif(not FLAC_BIN, reason="flac CLI not installed")
def test_verify_flags_albumartist_not_matching_folder(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "library_verify"))
    import verify
    from mutagen.flac import FLAC
    album = tmp_path / "Bach, Johann Sebastian" / "[2002] Cantatas"
    album.mkdir(parents=True)
    good, bad = album / "01 - a.flac", album / "02 - b.flac"
    for f, aa in ((good, "Bach, Johann Sebastian"),
                  (bad, "Johann Sebastian Bach; Bach Collegium Japan")):
        f.write_bytes(_make_real_flac(tmp_path))
        t = FLAC(f); t["ALBUMARTIST"] = [aa]; t.save()
    problems = verify.check_albumartist(album, [good, bad])
    assert len(problems) == 1 and "Bach Collegium Japan" in problems[0]
    assert verify.check_albumartist(album, [good]) == []
    # sanitized folder names still match their tag
    acdc = tmp_path / "AC_DC" / "[1980] Back in Black"; acdc.mkdir(parents=True)
    f = acdc / "01 - a.flac"; f.write_bytes(_make_real_flac(tmp_path))
    t = FLAC(f); t["ALBUMARTIST"] = ["AC/DC"]; t.save()
    assert verify.check_albumartist(acdc, [f]) == []


def test_failed_attempt_memory(tmp_path):
    s = DecisionStore(tmp_path / "d.json")
    assert not s.failed_recently("album:x")
    s.record_failed_attempt("album:x")
    assert s.failed_recently("album:x")
    assert not s.failed_recently("album:x", hours=0)


@pytest.mark.parametrize("raw,expected", [
    ("$uicideboy$ × Getter", "$uicideboy$"),
    ("Metallica with Michael Kamen conducting the San Francisco Symphony", "Metallica"),
])
def test_unicode_x_and_with_separators(raw, expected):
    s = detect(raw, set())
    assert s is not None and s.suggestion == expected


# ---------------------------------------------------------- cover normalizer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "cover_normalizer"))
import normalize as cov


def _img(p: Path, data: bytes):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def test_cover_dedupe_and_junk(tmp_path):
    d = tmp_path / "Album"; d.mkdir()
    (d / "01.flac").write_bytes(b"fLaC")
    _img(d / "cover.jpg", b"JPEGDATA-A")
    _img(d / "folder.jpg", b"JPEGDATA-A")        # exact dup of cover
    _img(d / "AlbumArtSmall.jpg", b"wmpjunk")    # junk
    _img(d / "back.jpg", b"JPEGDATA-B")          # distinct -> kept
    changes = cov.normalize_album_covers(d, apply=True)
    names = sorted(p.name for p in d.iterdir() if p.suffix == ".jpg")
    assert "cover.jpg" in names           # primary kept
    assert "back.jpg" in names            # distinct art kept
    assert "folder.jpg" not in names      # exact dup removed
    assert "AlbumArtSmall.jpg" not in names  # junk removed
    assert changes >= 2


def test_cover_jpeg_extension_renamed(tmp_path):
    d = tmp_path / "Album"; d.mkdir()
    (d / "01.flac").write_bytes(b"fLaC")
    _img(d / "cover.jpeg", b"JPEGDATA")          # .jpeg invisible to Rockbox
    cov.normalize_album_covers(d, apply=True)
    assert (d / "cover.jpg").exists()
    assert not (d / "cover.jpeg").exists()


def test_cover_promotes_primary_to_cover(tmp_path):
    d = tmp_path / "Album"; d.mkdir()
    (d / "01.flac").write_bytes(b"fLaC")
    _img(d / "folder.jpg", b"ART")               # no cover.* present
    cov.normalize_album_covers(d, apply=True)
    assert (d / "cover.jpg").exists()


def test_cover_junk_name_detection():
    assert cov.is_junk("AlbumArtSmall.jpg")
    assert cov.is_junk("AlbumArt_{12345}_Large.jpg")
    assert cov.is_junk("Thumbs.db")
    assert not cov.is_junk("cover.jpg")
    assert not cov.is_junk("booklet-03.jpg")


# tiny valid JPEG (1x1) so mutagen accepts the FLAC picture block
_JPEG_1x1 = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707"
    "07090908"
    + "0a" * 100) + b"\xff\xd9"


def test_write_cover_jpg_copies_jpeg_verbatim(tmp_path):
    from intake import _write_cover_jpg
    dst = tmp_path / "cover.jpg"
    assert _write_cover_jpg(_JPEG_1x1, "image/jpeg", dst) is True
    # already-JPEG bytes are stored byte-for-byte (lossless), not re-encoded
    assert dst.read_bytes() == _JPEG_1x1


def test_apply_cover_policy_keeps_when_no_art_and_no_mbid(tmp_path):
    from intake import apply_cover_policy
    d = tmp_path / "Album"; d.mkdir()
    (d / "01.flac").write_bytes(b"fLaC")          # not real audio -> no embedded art
    (d / "cover.jpg").write_bytes(b"existing")
    # no embedded art, no MBID, fetch disabled -> step 3: leave the cover as-is
    assert apply_cover_policy(d, mbid=None, fetch=False) == "kept"
    assert (d / "cover.jpg").read_bytes() == b"existing"


@pytest.mark.skipif(not FLAC_BIN, reason="flac CLI not installed")
def test_apply_cover_policy_embedded_wins_over_existing_cover(tmp_path):
    from intake import apply_cover_policy
    from mutagen.flac import FLAC, Picture
    d = tmp_path / "Album"; d.mkdir()
    (d / "01.flac").write_bytes(_make_real_flac(tmp_path))
    # embed art into the track
    a = FLAC(d / "01.flac")
    pic = Picture(); pic.type = 3; pic.mime = "image/jpeg"; pic.data = _JPEG_1x1
    a.add_picture(pic); a.save()
    # a different (wrong) external cover is already present
    (d / "cover.jpg").write_bytes(b"wrong-downloaded-cover")
    (d / "folder.jpg").write_bytes(b"wrong-downloaded-cover")
    assert apply_cover_policy(d, mbid=None, fetch=False) == "embedded"
    # embedded art overrides the wrong cover, and the shadowing folder.jpg is gone
    assert (d / "cover.jpg").read_bytes() == _JPEG_1x1
    assert not (d / "folder.jpg").exists()


# ------------------------------------------------- mirror sync: cover fallback

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "flac_mp3_sync"))
import sync as mp3sync

_SHUTIL = __import__("shutil")
_CAN_ENCODE = bool(FLAC_BIN and _SHUTIL.which("ffmpeg") and _SHUTIL.which("cjpeg"))


def _flac_with_art(tmp_path: Path, dst: Path, art: bool):
    """A real FLAC at dst, optionally carrying a real (decodable) embedded JPEG."""
    dst.write_bytes(_make_real_flac(tmp_path))
    if art:
        img = tmp_path / "art.jpg"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "color=c=red:s=64x64", "-frames:v", "1", str(img)], check=True)
        subprocess.run(["metaflac", f"--import-picture-from={img}", str(dst)], check=True)


@pytest.mark.skipif(not _CAN_ENCODE, reason="flac/ffmpeg/cjpeg not installed")
def test_sync_derives_mirror_cover_from_embedded_art(tmp_path):
    lib, mirror = tmp_path / "lib", tmp_path / "mirror"
    album = lib / "Artist" / "[2000] Album"; album.mkdir(parents=True)
    _flac_with_art(tmp_path, album / "01 - Song.flac", art=True)
    no_art = mp3sync.sync_images(lib, mirror, mp3sync.DEFAULT_EXCLUDES)
    cover = mirror / "Artist" / "[2000] Album" / "cover.jpg"
    assert no_art == []
    assert cover.exists()
    # device-safe: two quantization tables, so Rockbox renders it in color
    assert cover.read_bytes().count(b"\xff\xdb") == 2
    # the library itself is never written
    assert sorted(p.name for p in album.iterdir()) == ["01 - Song.flac"]


@pytest.mark.skipif(not _CAN_ENCODE, reason="flac/ffmpeg/cjpeg not installed")
def test_sync_keeps_embedded_derived_cover_and_reports_artless_album(tmp_path):
    lib, mirror = tmp_path / "lib", tmp_path / "mirror"
    with_art = lib / "A" / "[2000] Has Art"; with_art.mkdir(parents=True)
    no_art = lib / "B" / "[2001] No Art"; no_art.mkdir(parents=True)
    _flac_with_art(tmp_path, with_art / "01 - x.flac", art=True)
    _flac_with_art(tmp_path, no_art / "01 - y.flac", art=False)
    reported = mp3sync.sync_images(lib, mirror, mp3sync.DEFAULT_EXCLUDES)
    assert reported == [Path("B") / "[2001] No Art"]
    # a stale cover for the art-less album is an orphan; the derived one is not
    stale = mirror / "B" / "[2001] No Art" / "cover.jpg"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"stale")
    removed = mp3sync.remove_orphans(lib, mirror, mp3sync.DEFAULT_EXCLUDES)
    assert stale in removed
    assert (mirror / "A" / "[2000] Has Art" / "cover.jpg").exists()


def test_sync_removes_case_variant_cover_left_in_mirror(tmp_path):
    lib, mirror = tmp_path / "lib", tmp_path / "mirror"
    album = lib / "A" / "[2000] X"; album.mkdir(parents=True)
    (album / "cover.jpg").write_bytes(b"jpg")
    out = mirror / "A" / "[2000] X"; out.mkdir(parents=True)
    (out / "cover.jpg").write_bytes(b"device")
    (out / "Cover.jpg").write_bytes(b"stale")
    removed = mp3sync.remove_orphans(lib, mirror, mp3sync.DEFAULT_EXCLUDES)
    assert removed == [out / "Cover.jpg"]
    assert (out / "cover.jpg").exists()


# ------------------------------------------------- mirror: plex playlist export

import playlists as plexlists


def test_playlist_paths_map_to_mirror_and_names_are_fat_safe():
    root = "/ToshibaExternal/Music/Official"
    assert plexlists.mirror_relative(root + "/A/[2000] X/01 - y.FLAC", root) == "A/[2000] X/01 - y.mp3"
    assert plexlists.mirror_relative(root + "/A/[2000] X/01 - y.mp3", root + "/") == "A/[2000] X/01 - y.mp3"
    assert plexlists.mirror_relative("/elsewhere/A/01 - y.flac", root) is None
    assert plexlists.playlist_filename("[2] Best $uicideboy$") == "[2] Best $uicideboy$.m3u8"
    assert plexlists.playlist_filename('Rock: "Best"?') == "Rock_ _Best__.m3u8"
    text = plexlists.render_m3u8([(125, "A - y", "A/[2000] X/01 - y.mp3")])
    assert text.splitlines()[0] == "#EXTM3U" and plexlists.MARKER in text
    assert text.endswith("#EXTINF:125,A - y\nA/[2000] X/01 - y.mp3\n")
    rb = plexlists.render_m3u8([(125, "A - y", "A/[2000] X/01 - y.mp3")], plexlists.ROCKBOX_PREFIX)
    assert rb.endswith("\n/Music/A/[2000] X/01 - y.mp3\n")


# --- genre map / tag rules ---

from genre_normalizer import normalize as normalize_genres, needs_decision, suggest
from intake import plan_retag, apply_retag


def _lookup(table):
    from artist_normalizer import fold
    folded = {fold(k): v for k, v in table.items()}
    return lambda raw: folded.get(fold(raw))


def test_genres_semicolon_split_and_junk_dropped():
    got = normalize_genres(["Idm;Experimental;33;10;Electro", ""], _lookup({"idm": ["IDM"]}))
    assert got == ["IDM", "Experimental", "Electro"]


def test_genres_map_respells_splits_and_drops():
    table = {"Hip-Hop": ["Hip Hop"], "Rap/Hip Hop": ["Rap", "Hip Hop"], "Unknown genre": []}
    got = normalize_genres(["Hip-Hop", "Rap/Hip Hop", "Unknown genre", "Trap"], _lookup(table))
    assert got == ["Hip Hop", "Rap", "Trap"]


def test_genres_map_is_case_insensitive_and_clean_values_untouched():
    table = {"Chamber Music": ["Chamber Music"]}
    assert normalize_genres(["Chamber music", "Rock"], _lookup(table)) == ["Chamber Music", "Rock"]
    assert normalize_genres(["Rock", "Hard Rock"], _lookup({})) == ["Rock", "Hard Rock"]


def test_genres_needs_decision_only_for_undecided_joined_values():
    lookup = _lookup({"Folk/Country": ["Folk", "Country"]})
    assert needs_decision("Pop, Rock", lookup)
    assert not needs_decision("Folk/Country", lookup)
    assert not needs_decision("Hip Hop", lookup)
    assert not needs_decision("A;B", lookup)      # semicolons split without asking
    assert suggest("Indie Rock/Rock pop") == ["Indie Rock", "Rock pop"]


def test_store_genre_map_roundtrip(tmp_path):
    store = DecisionStore(tmp_path / "decisions.json")
    assert store.canonical_genres("Hip-Hop") is None
    store.set_canonical_genres("Hip-Hop", ["Hip Hop"])
    store.set_canonical_genres("Other", [])
    again = DecisionStore(tmp_path / "decisions.json")
    assert again.canonical_genres("hip-hop") == ["Hip Hop"]
    assert again.canonical_genres("Other") == []


def _silent_flac(path):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "anullsrc=r=8000:cl=mono", "-t", "0.2", str(path)], check=True)


def test_retag_flac_genres_and_single_album_artist(tmp_path):
    from mutagen.flac import FLAC
    f = tmp_path / "a.flac"
    _silent_flac(f)
    t = FLAC(f)
    t["genre"] = ["Hip-Hop", "Rap/Hip Hop"]
    t["albumartist"] = ["Bach, Johann Sebastian"]
    t["albumartists"] = ["Johann Sebastian Bach", "Bach Collegium Japan"]
    t["artists"] = ["Johann Sebastian Bach", "Masaaki Suzuki"]
    t.save()
    lookup = _lookup({"Hip-Hop": ["Hip Hop"], "Rap/Hip Hop": ["Rap", "Hip Hop"]})
    plan = plan_retag(f, lookup)
    assert plan["genres"][1] == ["Hip Hop", "Rap"]
    assert plan["albumartists"][1] == ["Bach, Johann Sebastian"]
    assert apply_retag(f, plan)
    t = FLAC(f)
    assert t["genre"] == ["Hip Hop", "Rap"]
    assert t["albumartists"] == ["Bach, Johann Sebastian"]
    assert t["artists"] == ["Johann Sebastian Bach", "Masaaki Suzuki"]   # track artists untouched
    assert plan_retag(f, lookup) == {}                                     # second pass is a no-op


def test_retag_mp3_joined_genre(tmp_path):
    from mutagen.id3 import ID3, TCON, TPE2
    f = tmp_path / "a.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "anullsrc=r=44100:cl=mono", "-t", "0.2", "-b:a", "64k", str(f)], check=True)
    t = ID3(f)
    t.delall("TCON")
    t.add(TCON(encoding=3, text=["Gothic;Hip Hop;Lo-Fi"]))
    t.add(TPE2(encoding=3, text=["BONES"]))
    t.save()
    plan = plan_retag(f, _lookup({}))
    assert plan["genres"][1] == ["Gothic", "Hip Hop", "Lo-Fi"]
    assert "albumartists" not in plan          # no ALBUMARTISTS tag, nothing to reduce
    assert apply_retag(f, plan)
    assert list(ID3(f)["TCON"].text) == ["Gothic", "Hip Hop", "Lo-Fi"]


def test_artist_alias_renames_track_credits(tmp_path):
    from intake import rename_credits
    alias = {"ye": "Kanye West"}.get
    look = lambda v: alias(v.casefold())
    assert rename_credits("JAY-Z & Ye", look) == "JAY-Z & Kanye West"
    assert rename_credits("Ye feat. Frank Ocean", look) == "Kanye West feat. Frank Ocean"
    assert rename_credits("Yeat", look) == "Yeat"                      # contains, is not, the alias
    assert rename_credits("Lil Ye Man", look) == "Lil Ye Man"

    f = tmp_path / "t.flac"
    _silent_flac(f)
    from mutagen.flac import FLAC
    t = FLAC(f)
    t["artist"] = ["JAY-Z & Ye"]; t["artists"] = ["JAY-Z", "Ye", "Kanye West"]
    t["albumartist"] = ["Kanye West"]; t["genre"] = ["Hip Hop"]
    t.save()
    plan = plan_retag(f, _lookup({}), look)
    assert plan["artists"] == (["JAY-Z", "Ye", "Kanye West"], ["JAY-Z", "Kanye West"])   # no repeat
    assert apply_retag(f, plan)
    t = FLAC(f)
    assert t["artist"] == ["JAY-Z & Kanye West"] and t["artists"] == ["JAY-Z", "Kanye West"]
    assert plan_retag(f, _lookup({}), look) == {}
    assert plan_retag(f, _lookup({})) == {}                           # no alias map given


def test_artist_alias_store_roundtrip(tmp_path):
    store = DecisionStore(tmp_path / "d.json")
    assert store.artist_alias("Ye") is None
    store.set_artist_alias("Ye", "Kanye West")
    assert DecisionStore(tmp_path / "d.json").artist_alias("ye") == "Kanye West"

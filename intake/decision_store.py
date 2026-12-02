#!/usr/bin/env python3
"""
Persistent memory for manual intake decisions, keyed by audio content (see audio_keys).

The store lives inside the library (<library>/.music-tools/decisions.json) so it is
backed up together with the music. It is saved after every mutation (atomic
write-to-temp + rename), so an interrupted run never loses answers.

Sections:
  tracks      track_key -> {"allowed_mp3": bool, "corrupt": "ignore"|"seen",
                            "format": "keep"|"converted"|..., "note": str}
  albums      album_key -> {"action": "mbid"|"asis", "mbid": str,
                            "artist": str, "album": str, "year": str,
                            "release_type": str, "track_keys": [...], "decided_at": iso}
  artist_map  lowercased raw albumartist -> canonical primary artist
              (identity mapping means "user said keep as-is")
  artist_alias  folded artist name -> the one name to credit on tracks, for an
              artist known under several names ("Ye" -> "Kanye West"). Unlike
              artist_map, which only decides where an album is filed, this
              rewrites the ARTIST / ARTISTS tags.
  genre_map   folded raw genre value -> list of genres to write instead
              (one-item list = respell or keep, several = split, empty = drop;
              see genre_normalizer)
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from artist_normalizer import fold

SCHEMA_VERSION = 1


class DecisionStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.mutations = 0   # decisions saved during this process's lifetime
        self.data = {
            "schema_version": SCHEMA_VERSION,
            "tracks": {},
            "albums": {},
            "artist_map": {},
            "artist_alias": {},
            "genre_map": {},
            "attempts": {},   # album_key -> iso time of last failed quiet match
        }
        if self.path.exists():
            loaded = json.loads(self.path.read_text())
            if loaded.get("schema_version", 1) > SCHEMA_VERSION:
                raise RuntimeError(
                    f"{self.path} was written by a newer tool "
                    f"(schema {loaded.get('schema_version')} > {SCHEMA_VERSION})"
                )
            for section in ("tracks", "albums", "artist_map", "artist_alias", "genre_map", "attempts"):
                self.data[section].update(loaded.get(section, {}))

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1, sort_keys=True)
                f.write("\n")
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # --- tracks ---

    def track(self, key: str) -> dict:
        return self.data["tracks"].get(key, {})

    def set_track(self, key: str, **fields):
        entry = self.data["tracks"].setdefault(key, {})
        entry.update(fields)
        entry["decided_at"] = _now()
        self.mutations += 1
        self.save()

    # --- albums ---

    def album(self, key: str) -> dict:
        return self.data["albums"].get(key, {})

    def set_album(self, key: str, *, action: str, track_keys: list[str], **fields):
        entry = {"action": action, "track_keys": sorted(track_keys),
                 "decided_at": _now(), **fields}
        self.data["albums"][key] = entry
        self.mutations += 1
        self.save()

    def fuzzy_album(self, track_keys: list[str], threshold: float = 0.8) -> tuple[str, dict] | None:
        """Best stored album sharing >= threshold of the given track keys.

        Catches re-staged albums that gained/lost a track (different exact key)."""
        if not track_keys:
            return None
        keys = set(track_keys)
        best = None
        best_overlap = 0.0
        for akey, entry in self.data["albums"].items():
            stored = set(entry.get("track_keys", []))
            if not stored:
                continue
            overlap = len(keys & stored) / max(len(keys), len(stored))
            if overlap > best_overlap:
                best_overlap = overlap
                best = (akey, entry)
        if best and best_overlap >= threshold:
            return best
        return None

    # --- match attempts ---

    def failed_recently(self, album_key: str, hours: float = 72.0) -> bool:
        """True if a quiet MusicBrainz match for this album failed within
        `hours` — no point re-querying the same data."""
        raw = self.data["attempts"].get(album_key)
        if not raw:
            return False
        try:
            then = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc)
        except ValueError:
            return False
        return (datetime.now(timezone.utc) - then).total_seconds() < hours * 3600

    def record_failed_attempt(self, album_key: str):
        self.data["attempts"][album_key] = _now()
        self.save()

    # --- artist map ---

    def canonical_artist(self, raw: str) -> str | None:
        hit = self.data["artist_map"].get(fold(raw))
        if hit is None:
            # entries written before fold() existed used plain lowercasing
            hit = self.data["artist_map"].get(raw.strip().lower())
        return hit

    def set_canonical_artist(self, raw: str, canonical: str):
        self.data["artist_map"][fold(raw)] = canonical.strip()
        self.mutations += 1
        self.save()

    # --- artist aliases ---

    def artist_alias(self, raw: str) -> str | None:
        """The one name to credit for an artist known under several names."""
        return self.data["artist_alias"].get(fold(raw))

    def set_artist_alias(self, raw: str, canonical: str):
        self.data["artist_alias"][fold(raw)] = canonical.strip()
        self.mutations += 1
        self.save()

    # --- genre map ---

    def canonical_genres(self, raw: str) -> list[str] | None:
        hit = self.data["genre_map"].get(fold(raw))
        return list(hit) if hit is not None else None

    def set_canonical_genres(self, raw: str, genres: list[str]):
        self.data["genre_map"][fold(raw)] = [g.strip() for g in genres if g.strip()]
        self.mutations += 1
        self.save()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

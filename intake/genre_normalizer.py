#!/usr/bin/env python3
"""
Genre tag cleanup.

A track's genres live in separate GENRE tags, one genre each. Rips and stores
break that in a few ways, and tag-driven players then list every broken value as
its own genre:

  one tag holding a list    "Gothic;Hip Hop;Lo-Fi"      (MP3s, some taggers)
  store categories          "Rap/Hip Hop", "Pop, Rock"
  spelling twins            "Hip-Hop" vs "Hip Hop", "Idm" vs "IDM"
  translations              "Classique", "Clásica"
  junk                      "", "33", "Unknown genre"

Only two things happen without a decision: a semicolon-joined tag is split, and
empty or number-only values are dropped. Everything else comes from the decision
store's genre_map (raw value -> list of genres to write, empty list = drop), so
the same library always ends up with the same genres.

Values that look joined ("/" or ", ") and have no genre_map entry are reported
by needs_decision(); the pipeline asks once per value and remembers the answer.
"""

import re
from typing import Callable, Iterable

from artist_normalizer import fold

_NUMERIC = re.compile(r"^[\d\s().\-]*$")
_JOINED = re.compile(r"/|,\s")

Lookup = Callable[[str], "list[str] | None"]


def is_junk(value: str) -> bool:
    """Empty or number-only values are never genres."""
    return bool(_NUMERIC.match(value.strip()))


def split_semicolons(value: str) -> list[str]:
    return [p.strip() for p in value.split(";") if not is_junk(p)]


def needs_decision(value: str, lookup: Lookup) -> bool:
    """True for a value that looks like several genres in one and has no stored answer."""
    value = value.strip()
    if is_junk(value) or ";" in value or lookup(value) is not None:
        return False
    return bool(_JOINED.search(value))


def suggest(value: str) -> list[str]:
    """Naive split offered as the default answer for an undecided joined value."""
    return [p.strip() for p in re.split(r"/|,\s", value) if not is_junk(p)]


def normalize(values: Iterable[str], lookup: Lookup) -> list[str]:
    """Genres to write for a track's current genre values, order kept, no repeats."""
    out: list[str] = []
    seen: set[str] = set()

    def emit(genre: str):
        key = fold(genre)
        if key and key not in seen:
            seen.add(key)
            out.append(genre)

    def resolve(raw: str):
        mapped = lookup(raw)
        if mapped is not None:
            for genre in mapped:
                emit(genre)
        elif not is_junk(raw):
            emit(raw)

    for raw in values:
        raw = raw.strip()
        if lookup(raw) is None and ";" in raw:
            for part in split_semicolons(raw):
                resolve(part)
        else:
            resolve(raw)
    return out

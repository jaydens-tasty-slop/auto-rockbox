"""The scale set: a card at the size limits (`arb media-scale`).

A synthetic library of tiny tagged MP3s, laid out like a real one
(scale/library/ARTIST/ALBUM/NN TITLE.mp3, ALBUM_TRACKS a album and
ARTIST_ALBUMS albums an artist), every title unique and of a real library's
length, so the database's sort and the folder scans meet a big collection's
counts and string sizes; and folders of exactly FOLDERS entries
(scale/folders/NNNN/), the file browser's limit and one past it. The folders
carry a database.ignore, so the library alone sets the database's track
count. Every clip is the same half second of silence (no sound on the
speaker or Line In), a few hundred bytes after its tag.

scale/manifest.json lists the counts. Copy OUT's contents to the card root,
e.g. `arb yp3 card-run 'cp -r OUT/. "$MP/"'`.
"""

from __future__ import annotations

import json
import random
import shutil
import struct
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

TRACKS = 9500               # a reporter's library (rockbox issue 10)
FOLDERS = (255, 256, 512, 513, 2000)
ALBUM_TRACKS = 12
ARTIST_ALBUMS = 4
DIR = "scale"
SEED = 10

WORDS = ("amber", "harbour", "static", "velvet", "lantern", "orbit", "paper",
         "river", "signal", "winter", "copper", "echo", "garden", "hollow",
         "midnight", "neon", "quiet", "satellite", "tide", "wire", "glass",
         "north", "ember", "parade", "silver", "thunder", "violet", "willow")

CLIP = ["nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
        "-i", "anullsrc=r=8000:cl=mono", "-t", "0.5", "-c:a", "libmp3lame",
        "-b:a", "8k", "-map_metadata", "-1", "-id3v2_version", "0",
        "-write_xing", "0", "-f", "mp3"]


def id3(frames: Sequence[tuple[str, str]]) -> bytes:
    """An ID3v2.3 tag of Latin-1 text frames"""
    body = b""
    for fid, text in frames:
        data = b"\0" + text.encode("latin-1")
        body += fid.encode("ascii") + struct.pack(">I", len(data)) + b"\0\0" + data
    n = len(body)
    size = bytes(((n >> 21) & 0x7f, (n >> 14) & 0x7f, (n >> 7) & 0x7f, n & 0x7f))
    return b"ID3\x03\x00\x00" + size + body


def clip() -> bytes:
    """The half second of silence every file carries, as MP3 frames"""
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "clip.mp3"
        subprocess.run([*CLIP, str(f)], check=True)
        return f.read_bytes()


def _phrase(rng: random.Random, n: int) -> str:
    return " ".join(rng.choice(WORDS).capitalize() for _ in range(n))


def scale(out: Path, *, tracks: int = TRACKS, folders: Sequence[int] = FOLDERS,
          audio: bytes | None = None,
          echo: Callable[[str], object] = print) -> dict:
    """Writes OUT/scale/ (the library of TRACKS and the folders of FOLDERS
    entries) and OUT/scale/manifest.json; returns the manifest. An existing
    OUT/scale/ is replaced."""
    top = out / DIR
    if top.exists():
        shutil.rmtree(top)
    audio = clip() if audio is None else audio
    rng = random.Random(SEED)
    lib = top / "library"
    albums = artists = 0
    artist = ""
    i = 0
    while i < tracks:
        if albums % ARTIST_ALBUMS == 0:
            artists += 1
            artist = f"{_phrase(rng, rng.randint(1, 3))} {artists:04d}"
        albums += 1
        album = f"{_phrase(rng, rng.randint(1, 4))} {albums:05d}"
        album_dir = lib / artist / album
        album_dir.mkdir(parents=True)
        year = str(1960 + albums % 60)
        genre = ("Rock", "Pop", "Jazz", "Electronic", "Folk", "Classical")[artists % 6]
        for n in range(min(ALBUM_TRACKS, tracks - i)):
            i += 1
            title = f"{_phrase(rng, rng.randint(1, 5))} {i:05d}"
            tag = id3([("TIT2", title), ("TPE1", artist), ("TALB", album),
                       ("TRCK", str(n + 1)), ("TYER", year), ("TCON", genre)])
            (album_dir / f"{n + 1:02d} {title}.mp3").write_bytes(tag + audio)
            if i % 1000 == 0:
                echo(f"{i} tracks")
    for count in folders:
        d = top / "folders" / f"{count:04d}"
        d.mkdir(parents=True)
        (d / "database.ignore").write_bytes(b"")
        # the database.ignore is an entry too: COUNT entries in all
        for k in range(count - 1):
            (d / f"{k + 1:04d} entry.mp3").write_bytes(audio)
    manifest = {"tracks": tracks, "albums": albums, "artists": artists,
                "library": f"/{DIR}/library",
                "folders": {f"/{DIR}/folders/{c:04d}": c for c in folders},
                "clip_bytes": len(audio)}
    (top / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    echo(f"{tracks} tracks in {albums} albums by {artists} artists; folders "
         + ", ".join(str(c) for c in folders))
    return manifest

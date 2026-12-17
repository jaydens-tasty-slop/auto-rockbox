"""`arb media-tone`: the test tone; `arb media`: the codec and video test
media; `arb media-codectest`: the torture's codec set; `arb media-stress`:
the codec stress set (auto_rockbox.media); `arb media-scale`: the scale
set (auto_rockbox.scale)."""

from __future__ import annotations

import subprocess
import sys
from argparse import Namespace
from pathlib import Path

from .. import media, scale
from ..registry import Context, arg, command


@command("media", help="make codec and video test media from a tone file", target=False, args=[
    arg("out", type=Path, help="output directory: codecs/, video/, manifest.json"),
    arg("--tone", type=Path, help="the tone (default [media] tone, build/audio/tone.wav)"),
    arg("--extra", type=Path, metavar="DIR", help="clips to copy (default [media] extra)"),
    arg("--mod", type=Path, metavar="FILE", help="a tracker module (default [media] mod)"),
    arg("--video", type=Path, nargs="*", metavar="FILE",
        help="videos to copy (default [media] videos)"),
])
def media_cmd(ctx: Context, args: Namespace) -> int:
    """Encodes the tone into a 12 s clip per codec and four test videos,
    copies the extra clips, module and videos, and writes OUT/manifest.json
    (see auto_rockbox.media). Copy codecs/ and video/ to the card."""
    conf = ctx.ws.section("media")
    videos = args.video if args.video is not None else [
        ctx.ws.root / v for v in conf.get("videos", [])]
    try:
        media.make(args.out, args.tone or conf.path("tone", "build/audio/tone.wav"),
                   extra=args.extra or conf.opt_path("extra"),
                   mod=args.mod or conf.opt_path("mod"), videos=videos,
                   video_size=conf.string("video_size", "160x128"))
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"arb media: {e}", file=sys.stderr)
        return 1
    print(args.out / "manifest.json")
    return 0


@command("media-tone", help="make the test tone the other sets are made from", target=False,
         args=[arg("out", type=Path, help="output directory: tone.wav, tone.mp3")])
def media_tone(ctx: Context, args: Namespace) -> int:
    """Writes the test tone (see auto_rockbox.media): OUT/tone.wav, the
    [media] tone the other sets are encoded from, and OUT/tone.mp3, the file
    the soak's card folder and dev runs play."""
    try:
        files = media.tone(args.out)
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"arb media-tone: {e}", file=sys.stderr)
        return 1
    for f in files:
        print(f)
    return 0


@command("media-codectest", help="make the torture's codec set: a tone clip per codec case",
         target=False, args=[
             arg("out", type=Path, help="output directory: codectest/, for the card root"),
             arg("--tone", type=Path,
                 help="the tone (default [media] tone, build/audio/tone.wav)"),
         ])
def media_codectest(ctx: Context, args: Namespace) -> int:
    """Encodes a 20 s clip of the tone per case of the torture's codec set
    (see auto_rockbox.media). Copy OUT's contents to the card root, e.g.
    `arb ts17 card-run 'cp -r OUT/. "$MP/"'`."""
    tone = args.tone or ctx.ws.section("media").path("tone", "build/audio/tone.wav")
    try:
        clips = media.codectest(args.out, tone)
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"arb media-codectest: {e}", file=sys.stderr)
        return 1
    print(f"{len(clips)} clips -> {args.out / media.CODECTEST_DIR}")
    return 0


@command("media-stress", help="make the codec stress set: a music clip per codec case",
         target=False, args=[
             arg("out", type=Path,
                 help="output directory: stress/ and Playlists/, for the card root"),
             arg("--source", type=Path, metavar="FILE",
                 help="music to encode (default [media] stress_source, "
                      "build/audio/codecs/flac_16_44.flac); a real song makes glitches easy "
                      "to hear"),
             arg("--start", type=float, default=0.0, metavar="S",
                 help="seconds into the source where each clip starts (default 0)"),
         ])
def media_stress(ctx: Context, args: Namespace) -> int:
    """Encodes a 30 s clip of the source per codec, bitrate and rate case,
    each titled by its case, and a playlist of them all, Playlists/Stress
    test.m3u8 (see auto_rockbox.media). Copy OUT's contents to the card
    root, e.g. `arb yp3 card-run 'cp -r OUT/. "$MP/"'`."""
    source = args.source or ctx.ws.section("media").path(
        "stress_source", "build/audio/codecs/flac_16_44.flac")
    try:
        clips = media.stress(args.out, source, start=args.start)
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"arb media-stress: {e}", file=sys.stderr)
        return 1
    print(f"{len(clips)} clips -> {args.out}")
    return 0


@command("media-scale", help="make the scale set: a big tagged library and folders at the "
                             "browser's limit", target=False, args=[
             arg("out", type=Path, help="output directory: scale/, for the card root"),
             arg("--tracks", type=int, default=scale.TRACKS, metavar="N",
                 help=f"tracks in the synthetic library (default {scale.TRACKS})"),
             arg("--folders", default=",".join(map(str, scale.FOLDERS)), metavar="N,N,...",
                 help="entries in each big folder (default %(default)s)"),
         ])
def media_scale(ctx: Context, args: Namespace) -> int:
    """Writes OUT/scale/: a library of N tiny tagged MP3s (unique titles,
    artist/album folders) and folders of exactly the given entry counts
    (see auto_rockbox.scale). Copy OUT's contents to the card root."""
    try:
        folders = [int(c) for c in args.folders.split(",") if c]
        scale.scale(args.out, tracks=args.tracks, folders=folders)
    except ValueError as e:
        print(f"arb media-scale: {e}", file=sys.stderr)
        return 2
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"arb media-scale: {e}", file=sys.stderr)
        return 1
    print(args.out / scale.DIR / "manifest.json")
    return 0

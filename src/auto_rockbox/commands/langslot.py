"""Compile a language slot (HAVE_FLASH_LANGUAGE builds) from a .lng."""

from __future__ import annotations

import hashlib
from argparse import Namespace
from pathlib import Path

from .. import langslot
from ..registry import Context, arg, command


@command("lang-slot", target=False,
         help="compile a .lng into a language slot image for the flash",
         args=[arg("lng", type=Path, help="the build's .lng (its .rockbox/langs/)"),
               arg("info", type=Path, help="the build's rockbox-info.txt"),
               arg("out", type=Path, help="the image: the slot's full size, padded with 0xFF"),
               arg("--erased", action="store_true",
                   help="write an erased slot instead (English); lng is ignored")])
def lang_slot(ctx: Context, args: Namespace) -> int:
    """Print the slot's flash offset and size and the image's sha256."""
    if args.erased:
        build = langslot.parse_info(args.info.read_text())
        body = b""
    else:
        body, build = langslot.compile_file(args.lng, args.info)
    args.out.write_bytes(body + b"\xff" * (build.size - len(body)))
    print(f"{args.out}: {'erased' if args.erased else args.lng.stem}, {len(body)} bytes used, "
          f"write at flash {build.offset:#x} ({build.size:#x} bytes); "
          f"sha256 [0, length) {hashlib.sha256(body).hexdigest()}")
    return 0

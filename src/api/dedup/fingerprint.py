"""A fingerprint of what a picture looks like, for spotting the same picture
posted twice.

The same image posted to two subreddits is two uploads. Each host re-encodes
and resizes what it is given, so the two files never match byte for byte, and
the two articles share no URL and often no words. What they do share is how
the picture looks, which is what this measures.

The fingerprint is a difference hash (dHash): the picture is reduced to 9x8
grey pixels, and each of the 64 bits says whether a pixel is brighter than the
one to its right. That throws away everything a re-encode changes (size,
format, compression, small colour shifts) and keeps the coarse layout of light
and dark, which a re-encode does not change. Two copies of one picture land a
few bits apart; two different pictures land about 32 apart. The Hamming
distance between two fingerprints is therefore a direct answer to "is this the
same picture", with a wide gap between yes and no.

Its known blind spot is a picture with no structure at all: a blank or nearly
flat image hashes to almost all zeros, so every blank image would match every
other one. Those get no fingerprint (see ``_FLAT_STDDEV``).
"""

import base64
import io
import logging
from dataclasses import dataclass
from typing import Optional

from PIL import Image, ImageOps, ImageStat

# Below this standard deviation of grey levels (0-255) a picture is treated as
# flat: a blank placeholder, a solid colour, a near-white banner. A flat image
# has no layout for the hash to describe, so its 64 bits are noise around zero
# and would match every other flat image.
_FLAT_STDDEV = 6.0

# Pillow refuses to decode images past ~179 megapixels by default, which is the
# right instinct for a fetcher of untrusted pictures. A fingerprint never needs
# more than a thumbnail, so the decoder is also asked for a reduced draft.
_DRAFT_SIZE = (256, 256)


@dataclass(frozen=True)
class Fingerprint:
    """A picture's 64 bit difference hash and its size in pixels.

    ``hash`` is stored as a signed 64 bit integer, because that is what a
    Postgres BIGINT holds. Only its bits mean anything.
    """

    hash: int
    width: int
    height: int


def _to_signed64(value: int) -> int:
    return value - (1 << 64) if value >= (1 << 63) else value


def distance(left: int, right: int) -> int:
    """How many of the 64 bits two fingerprints disagree on."""
    return bin((left ^ right) & ((1 << 64) - 1)).count("1")


def fingerprint_bytes(raw: bytes) -> Optional[Fingerprint]:
    """The fingerprint of an image file, or None when it has none.

    None means either that the bytes are not a picture Pillow can read, or
    that the picture is too flat to describe (see ``_FLAT_STDDEV``). Neither is
    an error worth raising: an article with no usable fingerprint is simply
    never matched on its picture, which is the cheap mistake.
    """
    try:
        with Image.open(io.BytesIO(raw)) as image:
            width, height = image.size
            # JPEG can decode straight to a reduced size, which makes a large
            # photo cheap; other formats ignore the request.
            image.draft("L", _DRAFT_SIZE)
            # A phone photo carries its rotation as metadata. Two uploads of
            # one photo can disagree on whether that was applied, so apply it.
            image = ImageOps.exif_transpose(image)
            grey = image.convert("L")
    except Exception as e:
        logging.debug(f"Not fingerprinting an unreadable image: {e}")
        return None

    if ImageStat.Stat(grey).stddev[0] < _FLAT_STDDEV:
        return None

    small = grey.resize((9, 8), Image.Resampling.LANCZOS)
    pixels = small.tobytes()  # one byte per pixel in "L" mode
    bits = 0
    for row in range(8):
        for col in range(8):
            left = pixels[row * 9 + col]
            right = pixels[row * 9 + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)

    return Fingerprint(hash=_to_signed64(bits), width=width, height=height)


def fingerprint_base64(image_base64: str) -> Optional[Fingerprint]:
    """``fingerprint_bytes`` for a picture already base64-encoded, which is the
    form the image fetcher hands back."""
    try:
        raw = base64.b64decode(image_base64)
    except Exception:
        return None
    return fingerprint_bytes(raw)

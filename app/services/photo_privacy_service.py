"""Photo privacy check: hide faces and identity documents in report photos.

Reporters sometimes photograph a person, an ID card or a passport by mistake.
The AI worker calls ``hide_personal_details`` on every new photo, scrambles
those areas and overwrites the stored photo. It runs there, not during the
upload, because it takes several seconds and reporters should not wait for it.
The vision provider only gets the result, and analysts cannot open a photo
until the worker has finished with it.

* Faces: OpenCV's YuNet detector, model file in ``app/assets`` (MIT licence).
* Identity documents: Tesseract reads the text, and wording found on IDs,
  passports and licences marks the area.

Both run on our own server; no photo leaves it for these checks. Selected by
``PHOTO_PRIVACY_PROVIDER`` (``mock`` changes nothing, ``local`` runs them).

No detector finds everything. This reduces accidental exposure; it does not
replace telling reporters to keep people and documents out of the photo.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from PIL import Image, ImageFilter

from app.core.config import settings

logger = logging.getLogger(__name__)

Box = Tuple[int, int, int, int]  # left, top, right, bottom in pixels

_FACE_MODEL = (
    Path(__file__).resolve().parent.parent
    / "assets"
    / "face_detection_yunet_2023mar.onnx"
)
# Lower than OpenCV's 0.9 default: hiding a patch of wall by mistake costs
# little, missing a face does not.
_FACE_SCORE = 0.6
_FACE_NMS = 0.3
_FACE_TOP_K = 5000
# YuNet handles faces of roughly 10 to 300 px. The full-size pass finds small
# faces, the reduced pass finds close-ups.
_FACE_PASS_SIZES = (1920, 640)
_FACE_PADDING = 0.25

# Time allowed for all text passes on one photo together.
_OCR_BUDGET_S = 20.0
_OCR_MIN_CONFIDENCE = 30.0
# (rotation, sharpen) for each reading of the photo, stopping at the first hit.
# Sharpening catches slightly out-of-focus cards but loses some tilted ones, so
# both are needed. 90 and 270 cover a card photographed sideways.
_OCR_PASSES = ((0, False), (0, True), (90, False), (270, False))

# Wording compared after removing everything except letters and digits.
# One of these is enough: it is not found on ordinary signs.
_STRONG_WORDING = (
    "DATEOFBIRTH",
    "IDENTITYCARD",
    "KITAMBULISHO",
    "DRIVINGLICENCE",
    "DRIVINGLICENSE",
    "HOLDERSSIGN",
    "BIRTHCERTIFICATE",
    "CERTIFICATEOFBIRTH",
)
# These also appear on public buildings and shopfronts, so two are needed.
_WEAK_WORDING = (
    "REPUBLICOFKENYA",
    "JAMHURIYAKENYA",
    "PASSPORT",
    "IDNUMBER",
    "IDNO",
    "SERIALNUMBER",
    "FULLNAMES",
    "SURNAME",
    "GIVENNAMES",
    "NATIONALITY",
    "PLACEOFBIRTH",
    "PLACEOFISSUE",
    "DATEOFISSUE",
    "DATEOFEXPIRY",
    "DISTRICTOFBIRTH",
)
# The machine-readable lines on passports and ID cards, e.g. "P<KENKAMAU<<".
_MRZ_RE = re.compile(r"[A-Z0-9<]*<<[A-Z0-9<]*")


class PhotoPrivacyError(RuntimeError):
    """The face check could not run, so the photo must not be used."""


@dataclass(frozen=True)
class Word:
    text: str
    box: Box


# ---------------------------------------------------------------------------
# Hiding
# ---------------------------------------------------------------------------


def _pad(box: Box, amount_x: int, amount_y: int, size: Tuple[int, int]) -> Box:
    left, top, right, bottom = box
    return (
        max(0, left - amount_x),
        max(0, top - amount_y),
        min(size[0], right + amount_x),
        min(size[1], bottom + amount_y),
    )


def hide_area(img: Image.Image, box: Box) -> None:
    """Scramble *box* in place.

    The area is reduced to a few coloured blocks and then smoothed. A plain
    blur can be partly reversed; here the detail is discarded.
    """
    width, height = box[2] - box[0], box[3] - box[1]
    if width <= 0 or height <= 0:
        return
    blocks = 6
    longest = max(width, height)
    small = (
        max(1, round(blocks * width / longest)),
        max(1, round(blocks * height / longest)),
    )
    patch = img.crop(box).resize(small, Image.Resampling.BOX)
    patch = patch.resize((width, height), Image.Resampling.NEAREST)
    patch = patch.filter(ImageFilter.GaussianBlur(longest / 20))
    img.paste(patch, box)


# ---------------------------------------------------------------------------
# Faces
# ---------------------------------------------------------------------------


def _overlaps(a: Box, b: Box) -> bool:
    """True when the two boxes share more than half of the smaller one."""
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    if width <= 0 or height <= 0:
        return False
    smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return width * height > 0.5 * smaller


def find_faces(img: Image.Image) -> List[Box]:
    """Return a padded box for every face in an RGB image."""
    import cv2
    import numpy as np

    found: List[Box] = []
    longest = max(img.size)
    # Small images need only one pass.
    sizes = {min(longest, size) for size in _FACE_PASS_SIZES}
    for size in sorted(sizes, reverse=True):
        scale = size / longest
        width = max(1, round(img.width * scale))
        height = max(1, round(img.height * scale))
        resized = img if scale == 1 else img.resize((width, height))
        pixels = np.ascontiguousarray(np.asarray(resized)[:, :, ::-1])  # RGB to BGR
        detector = cv2.FaceDetectorYN.create(
            str(_FACE_MODEL),
            "",
            (width, height),
            _FACE_SCORE,
            _FACE_NMS,
            _FACE_TOP_K,
        )
        _, faces = detector.detect(pixels)
        for face in faces if faces is not None else []:
            x, y, w, h = (float(value) / scale for value in face[:4])
            box = _pad(
                (round(x), round(y), round(x + w), round(y + h)),
                round(w * _FACE_PADDING),
                round(h * _FACE_PADDING),
                img.size,
            )
            if not any(_overlaps(box, other) for other in found):
                found.append(box)
    return found


# ---------------------------------------------------------------------------
# Identity documents
# ---------------------------------------------------------------------------


def _read_words(img: Image.Image, timeout: float) -> List[Word]:
    """Run Tesseract on *img* and return the words it is fairly sure about."""
    buf = io.BytesIO()
    img.convert("L").save(buf, format="BMP")
    done = subprocess.run(
        # psm 11: find text anywhere, in no particular order.
        ["tesseract", "stdin", "stdout", "--psm", "11", "-l", "eng", "tsv"],
        input=buf.getvalue(),
        capture_output=True,
        timeout=timeout,
        check=True,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    words: List[Word] = []
    rows = csv.DictReader(
        io.StringIO(done.stdout.decode("utf-8", "replace")),
        delimiter="\t",
        quoting=csv.QUOTE_NONE,
    )
    for row in rows:
        text = (row.get("text") or "").strip()
        if not text or float(row["conf"]) < _OCR_MIN_CONFIDENCE:
            continue
        left, top = int(row["left"]), int(row["top"])
        words.append(
            Word(
                text,
                (left, top, left + int(row["width"]), top + int(row["height"])),
            )
        )
    return words


def _matching_words(words: Sequence[Word], wording: str) -> List[Word]:
    """Return the run of words that spells *wording*, or an empty list."""
    joined = ""
    owners: List[int] = []
    for index, word in enumerate(words):
        clean = re.sub(r"[^A-Z0-9]", "", word.text.upper())
        joined += clean
        owners += [index] * len(clean)
    start = joined.find(wording)
    # Must begin a word, so "IDNO" is not found inside "DAVID NORTH".
    while start > 0 and owners[start] == owners[start - 1]:
        start = joined.find(wording, start + 1)
    if start < 0:
        return []
    first, last = owners[start], owners[start + len(wording) - 1]
    return list(words[first : last + 1])


def find_document(words: Sequence[Word], size: Tuple[int, int]) -> Optional[Box]:
    """Return the area of an identity document, or ``None``.

    Starts from the wording that gave the document away, then takes in the
    nearby text (name, number, dates) until there is none left close by.
    """
    strong = [m for w in _STRONG_WORDING if (m := _matching_words(words, w))]
    weak = [m for w in _WEAK_WORDING if (m := _matching_words(words, w))]
    mrz = [w for w in words if len(w.text) >= 10 and _MRZ_RE.fullmatch(w.text)]
    if not strong and not mrz and len(weak) < 2:
        return None

    seeds = [word for match in strong + weak for word in match] + mrz
    heights = sorted(word.box[3] - word.box[1] for word in seeds)
    reach = 5 * max(1, heights[len(heights) // 2])

    left = min(w.box[0] for w in seeds)
    top = min(w.box[1] for w in seeds)
    right = max(w.box[2] for w in seeds)
    bottom = max(w.box[3] for w in seeds)
    grew = True
    while grew:
        grew = False
        for word in words:
            wl, wt, wr, wb = word.box
            near = (
                wl <= right + reach
                and wr >= left - reach
                and wt <= bottom + reach
                and wb >= top - reach
            )
            inside = wl >= left and wt >= top and wr <= right and wb <= bottom
            if near and not inside:
                left, top = min(left, wl), min(top, wt)
                right, bottom = max(right, wr), max(bottom, wb)
                grew = True
    return _pad((left, top, right, bottom), reach, reach, size)


def _rotate_box_back(box: Box, rotation: int, size: Tuple[int, int]) -> Box:
    """Map a box found on ``img.rotate(rotation)`` back to the original image."""
    left, top, right, bottom = box
    width, height = size
    if rotation == 90:
        return (width - bottom, left, width - top, right)
    if rotation == 270:
        return (top, height - right, bottom, height - left)
    return box


def find_documents(img: Image.Image) -> List[Box]:
    """Return the area of an identity document in *img*, upright or sideways."""
    deadline = time.monotonic() + _OCR_BUDGET_S
    for rotation, sharpen in _OCR_PASSES:
        turned = img.rotate(rotation, expand=True) if rotation else img
        if sharpen:
            turned = turned.convert("L").filter(ImageFilter.UnsharpMask(3, 300, 0))
        box = find_document(
            _read_words(turned, max(0.1, deadline - time.monotonic())), turned.size
        )
        if box:
            return [_rotate_box_back(box, rotation, img.size)]
    return []


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def hide_personal_details(image_bytes: bytes) -> Optional[bytes]:
    """Return the photo with faces and documents hidden, or ``None`` if clean.

    Takes several seconds, so only the background worker calls it. A failed or
    timed-out text scan is logged and counts as "no document": losing a damage
    photo over it would be the worse outcome.

    Raises:
        PhotoPrivacyError: The face check could not run. The photo must not be
                           shown to anyone or sent on.
        ValueError: ``PHOTO_PRIVACY_PROVIDER`` is not a known value.
    """
    provider = settings.PHOTO_PRIVACY_PROVIDER.lower()
    if provider == "mock":
        return None
    if provider != "local":
        raise ValueError(
            f"Unknown PHOTO_PRIVACY_PROVIDER value: '{provider}'. "
            "Supported options: 'mock', 'local'."
        )

    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        faces = find_faces(img)
    except Exception as exc:
        raise PhotoPrivacyError(f"Face check failed: {type(exc).__name__}") from exc

    documents: List[Box] = []
    try:
        documents = find_documents(img)
    except Exception as exc:  # noqa: BLE001
        logger.error("Photo document check failed: %s", type(exc).__name__)

    if not faces and not documents:
        return None
    for box in faces + documents:
        hide_area(img, box)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85, optimize=True, subsampling=0)
    logger.info(
        "Photo privacy: hid %d face(s), %d document(s)", len(faces), len(documents)
    )
    return buf.getvalue()

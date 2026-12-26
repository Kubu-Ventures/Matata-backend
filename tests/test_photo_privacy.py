"""Tests for hiding faces and identity documents in report photos."""

import io
import subprocess
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from app.core.config import settings
from app.services import photo_privacy_service as svc
from app.services.photo_privacy_service import PhotoPrivacyError, Word


def _jpeg(size=(400, 300)) -> bytes:
    """A photo with fine detail everywhere, so hiding an area is measurable."""
    img = Image.effect_noise(size, 120).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _contrast(image_bytes: bytes, box) -> int:
    img = Image.open(io.BytesIO(image_bytes)).convert("L").crop(box)
    low, high = img.getextrema()
    return high - low


def _words(*rows, height=20, gap=40):
    """Lay out one list of words per row, left to right."""
    out = []
    for r, row in enumerate(rows):
        x = 100
        for text in row.split():
            width = 12 * len(text)
            y = 100 + r * gap
            out.append(Word(text, (x, y, x + width, y + height)))
            x += width + 10
    return out


SIZE = (1000, 800)


class TestFindDocument:
    def test_national_id_is_found_with_its_name_and_number(self):
        words = _words(
            "JAMHURI YA KENYA REPUBLIC OF KENYA",
            "ID NUMBER: 00000000",
            "FULL NAMES",
            "TEST PERSON",
        )
        left, top, right, bottom = svc.find_document(words, SIZE)
        for word in words:
            assert left <= word.box[0] and top <= word.box[1]
            assert right >= word.box[2] and bottom >= word.box[3]

    @pytest.mark.parametrize(
        "row",
        ["DATE OF BIRTH", "P<KENPERSON<<TEST<<<<<<<<", "National Identity Card"],
    )
    def test_strong_wording_is_enough_alone(self, row):
        assert svc.find_document(_words(row), SIZE) is not None

    @pytest.mark.parametrize(
        "rows",
        [
            ["REPUBLIC OF KENYA", "MINISTRY OF HEALTH", "MUKURU HEALTH CENTRE"],
            ["PASSPORT PHOTOS", "MPESA 0700 000 000"],
            ["DAVID NORTH HARDWARE"],
            [],
        ],
    )
    def test_ordinary_signs_are_left_alone(self, rows):
        assert svc.find_document(_words(*rows), SIZE) is None

    def test_far_away_text_is_not_hidden(self):
        far = Word("CLINIC", (900, 700, 990, 720))
        box = svc.find_document(_words("DATE OF BIRTH") + [far], SIZE)
        assert box[2] < 900 and box[3] < 700


@pytest.mark.parametrize("rotation", [90, 270])
def test_sideways_document_box_maps_back(rotation):
    img = Image.new("L", (300, 200))
    box = (40, 30, 120, 60)
    img.paste(255, box)
    turned = img.rotate(rotation, expand=True)
    assert svc._rotate_box_back(turned.getbbox(), rotation, img.size) == box


def test_read_words_parses_tesseract_output():
    header = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
        "left\ttop\twidth\theight\tconf\ttext\n"
    )
    rows = (
        "5\t1\t1\t1\t1\t1\t10\t20\t30\t40\t91.5\tDATE\n"
        '5\t1\t1\t1\t1\t2\t50\t20\t30\t40\t88\t"OF\n'
        "5\t1\t1\t1\t1\t3\t90\t20\t30\t40\t4\tnoise\n"
        "4\t1\t1\t1\t1\t0\t0\t0\t9\t9\t-1\t\n"
    )
    done = MagicMock(stdout=(header + rows).encode())
    with patch.object(svc.subprocess, "run", return_value=done):
        words = svc._read_words(Image.new("RGB", (100, 100)), 5)
    assert words == [Word("DATE", (10, 20, 40, 60)), Word('"OF', (50, 20, 80, 60))]


def test_every_reading_is_tried_until_a_document_is_found():
    found = _words("DATE OF BIRTH")
    img = Image.new("RGB", SIZE)
    with patch.object(svc, "_read_words", side_effect=[[], found]) as read:
        assert len(svc.find_documents(img)) == 1
    assert read.call_count == 2
    with patch.object(svc, "_read_words", return_value=[]) as read:
        assert svc.find_documents(img) == []
    assert read.call_count == len(svc._OCR_PASSES)


class TestFaces:
    def test_real_detector_finds_nothing_in_a_plain_photo(self):
        # Runs the bundled model for real, so a missing file or an OpenCV
        # change fails here.
        assert svc.find_faces(Image.new("RGB", (640, 480), "grey")) == []

    def test_same_face_from_both_passes_counts_once(self):
        assert svc._overlaps((0, 0, 100, 100), (10, 10, 90, 90))
        assert not svc._overlaps((0, 0, 100, 100), (200, 0, 300, 100))


class TestHidePersonalDetails:
    FACE, CARD = (20, 20, 120, 140), (200, 150, 380, 280)

    @pytest.fixture(autouse=True)
    def _local(self, monkeypatch):
        monkeypatch.setattr(settings, "PHOTO_PRIVACY_PROVIDER", "local")

    def _run(self, original, faces=(), documents=()):
        with (
            patch.object(svc, "find_faces", return_value=list(faces)),
            patch.object(svc, "find_documents", return_value=list(documents)),
        ):
            return svc.hide_personal_details(original)

    def test_hides_only_the_found_areas(self):
        original = _jpeg()
        image = self._run(original, [self.FACE], [self.CARD])
        for box in (self.FACE, self.CARD):
            assert _contrast(image, box) < 0.5 * _contrast(original, box)
        assert _contrast(image, (150, 10, 390, 130)) > 150

    def test_clean_photo_needs_no_change(self):
        assert self._run(_jpeg()) is None

    def test_failed_face_check_is_an_error(self):
        with patch.object(svc, "find_faces", side_effect=RuntimeError("boom")):
            with pytest.raises(PhotoPrivacyError):
                svc.hide_personal_details(_jpeg())

    def test_failed_text_scan_still_hides_faces(self):
        original = _jpeg()
        error = subprocess.TimeoutExpired("tesseract", 15)
        with (
            patch.object(svc, "find_faces", return_value=[self.FACE]),
            patch.object(svc, "_read_words", side_effect=error),
        ):
            image = svc.hide_personal_details(original)
        assert _contrast(image, self.FACE) < 0.5 * _contrast(original, self.FACE)

    def test_unknown_provider_is_an_error(self, monkeypatch):
        monkeypatch.setattr(settings, "PHOTO_PRIVACY_PROVIDER", "typo")
        with pytest.raises(ValueError):
            svc.hide_personal_details(_jpeg())

    def test_mock_provider_changes_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "PHOTO_PRIVACY_PROVIDER", "mock")
        assert self._run(_jpeg(), [self.FACE]) is None


class TestWorker:
    KEY = "reports/r/p.jpg"

    def _run(self, storage, hidden):
        from app.workers.ai_tasks import _hide_personal_details

        with (
            patch.object(svc, "hide_personal_details", return_value=hidden),
            patch(
                "app.services.storage_service.get_storage_service",
                return_value=storage,
            ),
        ):
            return _hide_personal_details("r", self.KEY, b"original")

    def test_overwrites_the_stored_photo(self):
        from app.services.storage_service import MockStorageService

        storage = MockStorageService()
        storage.store[self.KEY] = b"original"
        assert self._run(storage, b"hidden") == b"hidden"
        assert storage.store == {self.KEY: b"hidden"}

    def test_clean_photo_is_not_rewritten(self):
        storage = AsyncMock()
        assert self._run(storage, None) == b"original"
        storage.upload_image.assert_not_called()

    def test_failed_save_retries_and_goes_no_further(self):
        from app.services.vision_service import VisionAPIError

        storage = AsyncMock()
        storage.upload_image.side_effect = RuntimeError("down")
        with pytest.raises(VisionAPIError):
            self._run(storage, b"hidden")

    def test_failed_face_check_never_reaches_the_vision_provider(self):
        from app.services.vision_service import MockVisionProvider
        from app.workers import ai_tasks
        from tests.test_ai_tasks import _insert_report, _make_session_factory

        factory, _ = _make_session_factory()
        report_id = str(uuid.uuid4())
        _insert_report(factory, report_id=report_id)
        provider = MagicMock(spec=MockVisionProvider)
        with (
            patch.object(ai_tasks, "_SyncSessionLocal", factory),
            patch.object(ai_tasks, "_download_image", return_value=b"img"),
            patch.object(
                svc, "hide_personal_details", side_effect=PhotoPrivacyError("no")
            ),
        ):
            with pytest.raises(PhotoPrivacyError):
                ai_tasks._process_report_image_impl(report_id, provider)
        provider.analyse_damage_image.assert_not_called()

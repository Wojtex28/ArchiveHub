"""0.63.2: ogromne skany nie zabijają workera (limit pikseli, pomijanie pliku po awarii)."""

from datetime import timedelta

import pytest
from django.utils import timezone
from PIL import Image

from albums import worker_guard
from albums.importer import convert_scan, limited_size
from albums.models import Album, Photo
from albums.rotation import apply_rotations
from tests.test_rotation import make_photo, save, two_tone


@pytest.fixture
def album(db, tmp_path, settings):
    settings.ARCHIVEHUB_ALBUMS_DIR = tmp_path / "albumy"
    settings.DATA_DIR = tmp_path
    settings.ARCHIVEHUB_ROTATION_DELAY_SECONDS = 30
    return Album.objects.create(folder="01_Bereza", title="Bereza")


def test_limited_size():
    assert limited_size((4000, 3000), pixels=3_000_000) == (2000, 1500)
    assert limited_size((4000, 3000), side=1000, pixels=0) == (1000, 750)
    assert limited_size((400, 300), pixels=3_000_000) == (400, 300)


def test_import_shrinks_scan_over_pixel_limit(album, settings, tmp_path):
    settings.ARCHIVEHUB_ORIGINAL_MAX_PIXELS = 10_000
    for fmt, name in (("PNG", "a.png"), ("JPEG", "b.jpg")):
        source = tmp_path / name
        save(two_tone((800, 400)), source, fmt)
        photo = Photo(album=album, name=source.stem, source_name=name, position=1, checksum=name)
        width, height = convert_scan(source, photo)
        assert width * height <= 10_000 and abs(width / height - 2) < 0.05
        with Image.open(photo.original_path()) as original:
            assert original.size == (width, height)


def test_rotation_shrinks_huge_original_and_updates_size(album, settings):
    settings.ARCHIVEHUB_ORIGINAL_MAX_PIXELS = 200  # oryginał 40 × 20 = 800 px
    photo = make_photo(album, "img_big")
    Photo.objects.filter(pk=photo.pk).update(rotation=90, rotated_at=timezone.now() - timedelta(minutes=5))
    assert apply_rotations() == 1
    photo.refresh_from_db()
    assert (photo.width, photo.height) == (10, 20) and photo.applied_rotation == 90
    with Image.open(photo.original_path()) as original:
        assert original.size == (10, 20)


def test_work_that_killed_worker_is_skipped_after_restart(album, settings):
    photo = make_photo(album, "img_bomb")
    Photo.objects.filter(pk=photo.pk).update(rotation=90, rotated_at=timezone.now() - timedelta(minutes=5))
    key = f"obrot:{photo.pk}:awers"
    # Worker zapisał, nad czym pracuje, i zginął (np. zabity przez brak pamięci).
    with worker_guard.working_on(key):
        (settings.DATA_DIR / "worker-w-toku.txt").rename(settings.DATA_DIR / "zapis.txt")
    (settings.DATA_DIR / "zapis.txt").rename(settings.DATA_DIR / "worker-w-toku.txt")
    assert worker_guard.recover() == key
    assert worker_guard.recover() is None  # tylko raz
    apply_rotations()
    photo.refresh_from_db()
    assert photo.applied_rotation == 0  # pominięte, worker żyje dalej
    assert key in worker_guard.skipped()

"""Ochrona workera przed plikiem, na którym pada (0.63.2).

Gdy system zabija worker w trakcie pracy (np. brak pamięci przy ogromnym skanie), kontener startuje
od nowa i bierze się za ten sam plik, więc pada w kółko, a import, obroty i nocna kopia bazy stoją.
Przed pracą nad zdjęciem worker zapisuje, co robi; po starcie sprawdza, czy poprzednio coś
zostało niedokończone, i od tej pory to pomija (do ręcznego usunięcia wpisu albo pliku).
"""

import json
import logging
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings

logger = logging.getLogger("albums.importer")


def _current_file():
    return Path(settings.DATA_DIR) / "worker-w-toku.txt"


def _skipped_file():
    return Path(settings.DATA_DIR) / "worker-pominiete.json"


def skipped():
    """Klucze prac pominiętych po awarii (np. ``obrot:12:awers``, ``import:01_Album/skan.png``)."""
    try:
        return set(json.loads(_skipped_file().read_text()))
    except (OSError, ValueError):
        return set()


def recover():
    """Po starcie: praca, w której worker padł, trafia na listę pominiętych. Zwraca jej klucz."""
    current = _current_file()
    try:
        key = current.read_text().strip()
    except OSError:
        return None
    current.unlink(missing_ok=True)
    if not key:
        return None
    keys = skipped() | {key}
    try:
        _skipped_file().write_text(json.dumps(sorted(keys), ensure_ascii=False, indent=1))
    except OSError:
        logger.exception("Worker: nie mogę zapisać listy pominiętych")
    logger.error("Worker: poprzednio przerwał pracę przy %s (np. brak pamięci); od teraz to pomijam", key)
    return key


@contextmanager
def working_on(key):
    """Zapisuje, nad czym worker pracuje; wpis znika, gdy praca się skończy (także błędem)."""
    current = _current_file()
    try:
        current.write_text(key)
    except OSError:
        pass
    try:
        yield
    finally:
        current.unlink(missing_ok=True)

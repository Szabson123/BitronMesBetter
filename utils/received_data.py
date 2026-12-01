import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional, Tuple

from fastapi import Request

# Osobne pliki logów (poza stdout/stderr) - leżą obok projektu, niezależnie od katalogu startu serwera.
LOG_DIR = Path(__file__).resolve().parent.parent / "logs"

# Nagłówki z danymi logowania - nie zapisujemy ich wartości do pliku.
SENSITIVE_HEADERS = {"authorization", "proxy-authorization", "cookie", "x-api-key"}


def _file_logger(name: str, filename: str) -> logging.Logger:
    file_logger = logging.getLogger(name)
    file_logger.setLevel(logging.INFO)
    file_logger.propagate = False  # nie dubluj wpisów w konsoli / basicConfig

    if not file_logger.handlers:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            LOG_DIR / filename, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        file_logger.addHandler(handler)

    return file_logger


received_logger = _file_logger("received_data", "received_data.log")
debug_logger = _file_logger("received_debug", "received_debug.log")


async def log_raw_request(request: Request) -> None:
    """Debug: zrzuca cały przychodzący request (adres, nagłówki, surowe body) do received_debug.log."""
    body = await request.body()
    try:
        body_dump = body.decode("utf-8")
    except UnicodeDecodeError:
        body_dump = body  # nie-UTF-8: zapisz surowe bajty, żeby nic nie zgubić

    headers = {
        k: "***" if k.lower() in SENSITIVE_HEADERS else v
        for k, v in request.headers.items()
    }

    # %r trzyma całość w jednej linii (nowe linie z body widać jako \n)
    debug_logger.info(
        "%s %s client=%s headers=%s body=%r",
        request.method,
        request.url,
        request.client.host if request.client else None,
        json.dumps(headers, ensure_ascii=False),
        body_dump,
    )


def find_value(data: Any, key: str) -> Optional[str]:
    """Szuka klucza (bez rozróżniania wielkości liter) w dowolnie zagnieżdżonym JSON-ie.

    Zwraca pierwszą niepustą wartość skalarną (str/int/float) jako string albo None.
    """
    target = key.lower()

    if isinstance(data, dict):
        for k, v in data.items():
            if (
                isinstance(k, str)
                and k.lower() == target
                and isinstance(v, (str, int, float))
                and not isinstance(v, bool)
                and str(v).strip()
            ):
                return str(v).strip()
        for v in data.values():
            found = find_value(v, key)
            if found is not None:
                return found

    elif isinstance(data, list):
        for item in data:
            found = find_value(item, key)
            if found is not None:
                return found

    return None


def extract_parts_info(body: Any) -> Tuple[Optional[str], Optional[str]]:
    """Zwraca (idParts, msn) z dowolnego body; brakująca informacja = None."""
    return find_value(body, "idParts"), find_value(body, "msn")


def log_received_data(id_parts: str, msn: str) -> None:
    # json.dumps zabezpiecza przed wstrzyknięciem nowych linii do logu
    received_logger.info("idParts=%s msn=%s", json.dumps(id_parts), json.dumps(msn))

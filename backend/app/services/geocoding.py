# SPDX-License-Identifier: GPL-3.0-only
"""Opt-in, rate-limited OSM reverse geocoding with a persistent SQLite cache."""
from __future__ import annotations

import hashlib
import threading
import time
from datetime import datetime

import httpx

from app.core.config import settings
from app.db.database import SessionLocal
from app.db.models import GeocodeCache

_LOCK = threading.Lock()
_LAST_REQUEST = 0.0
_USER_AGENT = "GraphSieve/1.0 (+https://github.com/RomanKarb/GraphSieve)"


def reverse_geocode(latitude: float, longitude: float) -> dict[str, str] | None:
    """Resolve GPS to country/region/city/street label only when the owner opted in.

    Nominatim is queried no faster than one request/second and the result is cached
    persistently by rounded coordinates. Network failures are non-fatal.
    """
    if not settings.enable_reverse_geocoding:
        return None
    try:
        lat, lon = float(latitude), float(longitude)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        key = hashlib.sha256(f"{lat:.5f},{lon:.5f}".encode("ascii")).hexdigest()
    except (TypeError, ValueError, OverflowError):
        return None

    with SessionLocal() as db:
        cached = db.get(GeocodeCache, key)
        if cached:
            return {
                "country": cached.country or "",
                "region": cached.region or "",
                "city": cached.city or "",
                "label": cached.label or "",
            }

    global _LAST_REQUEST
    with _LOCK:
        delay = 1.05 - (time.monotonic() - _LAST_REQUEST)
        if delay > 0:
            time.sleep(delay)
        try:
            response = httpx.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={
                    "format": "jsonv2",
                    "lat": lat,
                    "lon": lon,
                    "zoom": 18,
                    "addressdetails": 1,
                    "accept-language": "ru,en",
                },
                headers={"User-Agent": _USER_AGENT},
                timeout=12.0,
            )
            _LAST_REQUEST = time.monotonic()
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError, OSError):
            _LAST_REQUEST = time.monotonic()
            return None

    if not isinstance(payload, dict):
        return None
    address = payload.get("address") or {}
    if not isinstance(address, dict):
        address = {}
    result = {
        "country": str(address.get("country") or "")[:120],
        "region": str(
            address.get("state") or address.get("region") or
            address.get("province") or address.get("state_district") or
            address.get("county") or ""
        )[:160],
        "city": str(
            address.get("city") or address.get("town") or address.get("village") or
            address.get("municipality") or address.get("hamlet") or
            address.get("suburb") or ""
        )[:160],
        "label": str(payload.get("display_name") or "")[:512],
    }
    if not any(result.values()):
        return None
    try:
        with SessionLocal() as db:
            cached = db.get(GeocodeCache, key)
            if cached is None:
                cached = GeocodeCache(cache_key=key)
                db.add(cached)
            cached.country = result["country"]
            cached.region = result["region"]
            cached.city = result["city"]
            cached.label = result["label"]
            cached.updated_at = datetime.utcnow()
            db.commit()
    except Exception:
        pass
    return result

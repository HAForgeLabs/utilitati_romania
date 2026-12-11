"""Persistența denumirilor vizuale ale locațiilor."""
from __future__ import annotations

import asyncio

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMENIU


class AliasuriLocatii:
    def __init__(self, hass: HomeAssistant) -> None:
        self._store = Store(hass, 1, f"{DOMENIU}_aliasuri_locatii")
        self._lock = asyncio.Lock()
        self._values: dict[str, str | None] | None = None

    async def actualizeaza(
        self, modificari: dict[str, str | None] | None = None, *, migrare: bool = False
    ) -> dict[str, str]:
        async with self._lock:
            if self._values is None:
                saved = await self._store.async_load()
                values = (saved or {}).get("aliasuri", {})
                self._values = dict(values)
            updated = dict(self._values)
            for key, value in (modificari or {}).items():
                if migrare and (key in updated or not value):
                    continue
                updated[key] = value or None
            if updated != self._values:
                # Păstrăm marcajele de ștergere pentru a împiedica migrările vechi.
                await self._store.async_save({"aliasuri": updated})
                self._values = updated
            return {key: value for key, value in self._values.items() if value is not None}


def obtine_manager_aliasuri(hass: HomeAssistant) -> AliasuriLocatii:
    data = hass.data.setdefault(DOMENIU, {})
    if "_aliasuri_locatii" not in data:
        data["_aliasuri_locatii"] = AliasuriLocatii(hass)
    return data["_aliasuri_locatii"]

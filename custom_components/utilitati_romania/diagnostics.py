from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_FURNIZOR, DOMENIU, FURNIZOR_ADMIN_GLOBAL


_CAMPURI_REDACTATE = {
    "utilizator", "parola", "cheie_licenta", "titlu", "nume", "adresa",
    "id_cont", "id_contract", "id_factura", "entry_id",
}


def _rezuma_instantaneu(instantaneu: Any | None) -> dict[str, Any] | None:
    if instantaneu is None:
        return None
    conturi = list(getattr(instantaneu, "conturi", []) or [])
    facturi = list(getattr(instantaneu, "facturi", []) or [])
    consumuri = list(getattr(instantaneu, "consumuri", []) or [])
    return {
        "furnizor": getattr(instantaneu, "furnizor", None),
        "conturi": len(conturi),
        "facturi": len(facturi),
        "consumuri": len(consumuri),
        "conturi_preview": [
            {
                "id_cont": getattr(cont, "id_cont", None),
                "nume": getattr(cont, "nume", None),
                "adresa": getattr(cont, "adresa", None),
                "id_contract": getattr(cont, "id_contract", None),
            }
            for cont in conturi[:10]
        ],
    }


def _coordonator(runtime: Any) -> Any:
    if isinstance(runtime, dict):
        return runtime.get("coordinator") or runtime.get("coordonator")
    return runtime if hasattr(runtime, "data") else None


def _rezuma_intrare(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    runtime = hass.data.get(DOMENIU, {}).get(entry.entry_id)
    coordonator = _coordonator(runtime)
    # Nu exportăm date brute, cookies, tokenuri, opțiuni arbitrare, URL-uri
    # sau chei dinamice care pot conține identificatori personali.
    return {
        "entry_id": entry.entry_id,
        "titlu": entry.title,
        "furnizor": entry.data.get(CONF_FURNIZOR),
        "versiune": entry.version,
        "versiune_minora": entry.minor_version,
        "intrare": {k: entry.data[k] for k in _CAMPURI_REDACTATE if k in entry.data},
        "optiuni": {k: entry.options[k] for k in _CAMPURI_REDACTATE if k in entry.options},
        "instantaneu": _rezuma_instantaneu(getattr(coordonator, "data", None)),
    }


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    rezultat = _rezuma_intrare(hass, entry)
    if entry.data.get(CONF_FURNIZOR) == FURNIZOR_ADMIN_GLOBAL:
        rezultat["intrari_runtime"] = [
            _rezuma_intrare(hass, intrare)
            for intrare in hass.config_entries.async_entries(DOMENIU)
            if intrare.entry_id != entry.entry_id
        ]
    return async_redact_data(rezultat, _CAMPURI_REDACTATE)

"""Validarea și indexarea tarifelor YellowGrid pe intervale reale de 15 minute."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import math
from typing import Any
from zoneinfo import ZoneInfo

from ..exceptions import EroareParsare

TZ_ROMANIA = ZoneInfo("Europe/Bucharest")
SFERT_ORA = timedelta(minutes=15)
CAMPURI_PRET = {
    "import_price": "importPrice",
    "export_price": "exportPrice",
    "pzu_import_price": "nextDayImportMarketPrice",
    "pzu_export_price": "nextDayExportMarketPrice",
}


def zi_locala(acum: datetime | None = None) -> date:
    return (acum or datetime.now(timezone.utc)).astimezone(TZ_ROMANIA).date()


def limite_zi(zi: date) -> tuple[datetime, datetime]:
    start = datetime.combine(zi, time.min, tzinfo=TZ_ROMANIA).astimezone(timezone.utc)
    stop = datetime.combine(zi + timedelta(days=1), time.min, tzinfo=TZ_ROMANIA).astimezone(timezone.utc)
    return start, stop


def parametri_zi(zi: date) -> tuple[str, str]:
    start, stop = limite_zi(zi)
    return (
        start.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        (stop - timedelta(milliseconds=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    )


def _moment(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        rezultat = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return rezultat if rezultat.tzinfo is not None else None


def _pret(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        numeric = float(value)
    except (ValueError, OverflowError):
        return None
    return numeric if math.isfinite(numeric) else None


def normalizare_tarife(payload: dict[str, Any], zi: date, device_id: str,
                         *, zi_viitoare: bool = False) -> dict[str, Any]:
    """Nu extrapolează intervale lipsă și nu publică o zi cu metadate greșite."""
    start, stop = limite_zi(zi)
    nr_intervale = (stop - start) // SFERT_ORA
    if not isinstance(payload, dict):
        raise EroareParsare("YellowGrid: format tarife invalid")
    if (str(payload.get("deviceId", "")).lower() != device_id.lower()
            or payload.get("selectedFilter") != "day"
            or _moment(payload.get("startDate")) != start
            or _moment(payload.get("endDate")) != stop - timedelta(milliseconds=1)):
        raise EroareParsare("YellowGrid: metadatele tarifelor nu corespund cererii")
    randuri = payload.get("earningsList")
    if not isinstance(randuri, list):
        raise EroareParsare("YellowGrid: lista tarifelor lipseste")
    rezultat: dict[str, Any] = {
        "data": zi.isoformat(), "stare": "nepublicate", "intervale": [],
        "intervale_asteptate": nr_intervale,
        "actualizat_la": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if not randuri:
        return rezultat
    indexate: dict[int, dict[str, Any]] = {}
    for rand in randuri:
        if not isinstance(rand, dict):
            raise EroareParsare("YellowGrid: interval de tarif invalid")
        index = rand.get("interval")
        if isinstance(index, bool) or not str(index).isdigit():
            raise EroareParsare("YellowGrid: index tarif invalid")
        index = int(index)
        if not 1 <= index <= nr_intervale or index in indexate:
            raise EroareParsare("YellowGrid: interval duplicat sau in afara zilei")
        valori = {key: _pret(rand.get(camp)) for key, camp in CAMPURI_PRET.items()}
        inceput = start + (index - 1) * SFERT_ORA
        indexate[index] = {
            "interval": index,
            "start": inceput.astimezone(TZ_ROMANIA).isoformat(),
            "end": (inceput + SFERT_ORA).astimezone(TZ_ROMANIA).isoformat(),
            **valori,
        }
    if len(indexate) != nr_intervale or any(
        item["import_price"] is None or item["export_price"] is None for item in indexate.values()
    ):
        rezultat["stare"] = "incomplete"
        return rezultat
    # Portalul marchează tarifele de mâine ca nepublicate dacă oricare dintre
    # prețurile de import/export este zero. Pentru azi, zero punctual rămâne valid.
    if (zi_viitoare and any(item["import_price"] == 0 or item["export_price"] == 0 for item in indexate.values())) or all(
        item["import_price"] == 0 and item["export_price"] == 0 for item in indexate.values()
    ):
        return rezultat
    rezultat["stare"] = "publicate"
    rezultat["intervale"] = [indexate[i] for i in range(1, nr_intervale + 1)]
    return rezultat


def tarif_curent(plan: dict[str, Any] | None, acum: datetime | None = None) -> dict[str, Any] | None:
    acum = acum or datetime.now(timezone.utc)
    if not plan or plan.get("stare") != "publicate" or plan.get("data") != zi_locala(acum).isoformat():
        return None
    start, stop = limite_zi(zi_locala(acum))
    moment = acum.astimezone(timezone.utc)
    if not start <= moment < stop:
        return None
    index = (moment - start) // SFERT_ORA
    valori = plan.get("intervale") or []
    return valori[index] if index < len(valori) else None


def extrema_tarif(plan: dict[str, Any] | None, camp: str, maxim: bool = False) -> dict[str, Any] | None:
    """Primul interval cronologic care atinge extrema, inclusiv prețuri negative."""
    if not plan or plan.get("stare") != "publicate" or camp not in CAMPURI_PRET:
        return None
    intervale = [r for r in plan.get("intervale", []) if _pret(r.get(camp)) is not None]
    if not intervale:
        return None
    return (max if maxim else min)(intervale, key=lambda r: r[camp])


def varsta_plan(plan: dict[str, Any] | None, acum: datetime | None = None) -> float | None:
    if not plan or plan.get("stare") != "publicate":
        return None
    moment = _moment(plan.get("actualizat_la"))
    if moment is None:
        return None
    secunde = ((acum or datetime.now(timezone.utc)) - moment).total_seconds()
    return secunde if secunde >= 0 else None

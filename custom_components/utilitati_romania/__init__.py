from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote

from homeassistant.components import persistent_notification, websocket_api
import voluptuous as vol
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CONF_FURNIZOR,
    FURNIZOR_YELLOWGRID,
    CONF_PREMISE_LABEL,
    CONF_ACCOUNT_ID,
    CONF_CONTRACT_ID,
    CONF_MOBILE_NOTIFY_SERVICE,
    DOMENIU,
    PLATFORME,
    FURNIZOR_ADMIN_GLOBAL,
    SERVICIU_RELOAD_ALL,
    SERVICIU_OPEN_PROVIDER,
    SERVICIU_SET_INVOICE_STATUS,
    SERVICIU_SUBMIT_READING,
    SERVICIU_SET_NOTIFICATION_PREFERENCES,
    SERVICIU_SET_CONSUMPTION_POINT_VISIBILITY,
    SERVICIU_SET_DISTRIBUTION_SUPPLIER_LINKS,
    SIGNAL_LICENTA_ACTUALIZATA,
)
from .coordonator import CoordonatorUtilitatiRomania
from .modele import ConsumUtilitate, ContUtilitate, FacturaUtilitate, InstantaneuFurnizor
from .grupare_facturi import async_incarca_grupari_facturi
from .aliasuri_locatii import obtine_manager_aliasuri
from .locuri_ignorate import (
    async_incarca_locuri_ignorate,
    async_seteaza_loc_consum_ignorat,
)
from .facturi_status_manual import (
    async_incarca_statusuri_facturi_manuale,
    async_seteaza_status_manual_factura,
)
from .deer_device import alias_loc_deer, slug_loc_deer
from .eon_device import alias_loc_eon, slug_loc_eon
from .hidro_device import alias_loc_consum, slug_loc_consum
from .myelectrica_device import alias_loc_myelectrica, slug_loc_myelectrica
from .ebloc_device import alias_loc_ebloc, slug_loc_ebloc
from .naming import build_provider_slug, extract_street_slug
from .storage_citiri import async_salveaza_citire
from .notificari import async_salveaza_preferinte_notificari
from .asocieri_distributie import (
    async_incarca_asocieri_distributie,
    async_salveaza_asocieri_distributie,
)
from .licentiere import async_salveaza_licenta_in_intrare, async_verifica_licenta
from .dashboard_yellowgrid import descriere_panou_yellowgrid

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMENIU)

_LOGGER = logging.getLogger(__name__)


def _log_temporar(*_args, **_kwargs) -> None:
    return None


_FRONTEND_VERSION = "1.19.11b1"
_LOVELACE_RESOURCE_BASE_URL = "/utilitati_romania/utilitati_romania-card.js"
_PANEL_RESOURCE_BASE_URL = "/utilitati_romania/utilitati-romania-panel.js"
_LOVELACE_RESOURCE_URL = f"{_LOVELACE_RESOURCE_BASE_URL}?v={_FRONTEND_VERSION}"
_PANEL_RESOURCE_URL = f"{_PANEL_RESOURCE_BASE_URL}?v={_FRONTEND_VERSION}"
_LOVELACE_NOTIFICATION_ID = "utilitati_romania_card_resource"
_ADMIN_PLATFORME = [Platform.SENSOR, Platform.BUTTON, Platform.TEXT, Platform.SELECT]

_STARTUP_SNAPSHOT_STORAGE_VERSION = 1
_STARTUP_SNAPSHOT_STORAGE_KEY = f"{DOMENIU}.startup_snapshots"
_STARTUP_REFRESH_STAGGER_SECONDS = 8


def _startup_snapshot_store(hass: HomeAssistant) -> Store:
    return Store(hass, _STARTUP_SNAPSHOT_STORAGE_VERSION, _STARTUP_SNAPSHOT_STORAGE_KEY)


def _json_safe_snapshot_value(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_safe_snapshot_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe_snapshot_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _parse_snapshot_date(value):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _serialize_startup_snapshot(snapshot: InstantaneuFurnizor) -> dict:
    return _json_safe_snapshot_value(asdict(snapshot))


def _deserialize_startup_snapshot(payload: dict | None) -> InstantaneuFurnizor | None:
    if not isinstance(payload, dict):
        return None
    try:
        conturi = [ContUtilitate(**item) for item in payload.get("conturi", []) if isinstance(item, dict)]
        facturi = []
        for item in payload.get("facturi", []):
            if not isinstance(item, dict):
                continue
            item = dict(item)
            item["data_emitere"] = _parse_snapshot_date(item.get("data_emitere"))
            item["data_scadenta"] = _parse_snapshot_date(item.get("data_scadenta"))
            facturi.append(FacturaUtilitate(**item))
        consumuri = [ConsumUtilitate(**item) for item in payload.get("consumuri", []) if isinstance(item, dict)]
        return InstantaneuFurnizor(
            furnizor=str(payload.get("furnizor") or ""),
            titlu=str(payload.get("titlu") or payload.get("furnizor") or ""),
            conturi=conturi,
            facturi=facturi,
            consumuri=consumuri,
            extra=payload.get("extra") if isinstance(payload.get("extra"), dict) else {},
        )
    except (TypeError, ValueError):
        _LOGGER.debug("Snapshot de pornire invalid", exc_info=True)
        return None


async def _async_load_startup_snapshot(hass: HomeAssistant, entry_id: str) -> InstantaneuFurnizor | None:
    snapshots = hass.data[DOMENIU].get("_startup_snapshots")
    if snapshots is None:
        raw = await _startup_snapshot_store(hass).async_load()
        snapshots = raw if isinstance(raw, dict) else {}
        hass.data[DOMENIU]["_startup_snapshots"] = snapshots
    return _deserialize_startup_snapshot(snapshots.get(entry_id))


async def _async_save_startup_snapshot(
    hass: HomeAssistant, entry_id: str, snapshot: InstantaneuFurnizor
) -> None:
    snapshots = hass.data[DOMENIU].setdefault("_startup_snapshots", {})
    snapshots[entry_id] = _serialize_startup_snapshot(snapshot)
    await _startup_snapshot_store(hass).async_save(snapshots)


def _async_schedule_startup_refresh(
    hass: HomeAssistant, entry: ConfigEntry, coordonator: CoordonatorUtilitatiRomania,
    *, snapshot_loaded: bool, furnizor: str,
) -> None:
    refreshed = hass.data[DOMENIU].setdefault("_startup_refreshed_entries", set())
    deja_actualizat = entry.entry_id in refreshed
    if deja_actualizat and furnizor != "ebloc":
        return
    refreshed.add(entry.entry_id)

    if deja_actualizat:
        # După reautentificare eBloc, verificăm noua sesiune imediat, chiar
        # dacă snapshotul persistent există deja în aceeași pornire HA.
        delay = 0
    else:
        sequence = hass.data[DOMENIU].setdefault("_startup_refresh_sequence", 0)
        hass.data[DOMENIU]["_startup_refresh_sequence"] = sequence + 1
        delay = sequence * _STARTUP_REFRESH_STAGGER_SECONDS

    async def _run_refresh() -> None:
        if delay:
            await asyncio.sleep(delay)
        if hass.data.get(DOMENIU, {}).get(entry.entry_id) is not coordonator:
            return
        started = time.monotonic()
        _log_temporar(
            "[UR STARTUP DIAG] background_refresh_start entry=%s furnizor=%s delay=%ss",
            entry.entry_id, furnizor, delay,
        )
        try:
            await coordonator.async_refresh()
            if not coordonator.last_update_success or coordonator.data is None:
                _log_temporar(
                    "[UR STARTUP DIAG] background_refresh_failed entry=%s furnizor=%s durata=%.3fs eroare=%s",
                    entry.entry_id, furnizor, time.monotonic() - started, coordonator.last_exception,
                )
                return
            await _async_save_startup_snapshot(hass, entry.entry_id, coordonator.data)
            needs_initial_reload = not snapshot_loaded
            _log_temporar(
                "[UR STARTUP DIAG] background_refresh_done entry=%s furnizor=%s durata=%.3fs initial_reload=%s",
                entry.entry_id, furnizor, time.monotonic() - started, needs_initial_reload,
            )
            if needs_initial_reload and hass.data.get(DOMENIU, {}).get(entry.entry_id) is coordonator:
                await hass.config_entries.async_reload(entry.entry_id)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _log_temporar(
                "[UR STARTUP DIAG] background_refresh_exception entry=%s furnizor=%s durata=%.3fs eroare=%s",
                entry.entry_id, furnizor, time.monotonic() - started, err,
            )

    def _create_refresh_task() -> None:
        hass.async_create_background_task(
            _run_refresh(), f"utilitati_romania_initial_refresh_{entry.entry_id}"
        )

    async def _launch_after_started(_event) -> None:
        _create_refresh_task()

    if hass.is_running:
        _create_refresh_task()
    else:
        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED, _launch_after_started
        )



@websocket_api.websocket_command({
    vol.Required("type"): "utilitati_romania/location_aliases",
    vol.Optional("changes"): {vol.All(str, vol.Length(min=1, max=2048)): vol.Any(None, vol.All(str, vol.Length(max=1024)))},
    vol.Optional("migrate", default=False): bool,
})
@websocket_api.async_response
async def _websocket_location_aliases(hass, connection, msg):
    changes = msg.get("changes")
    if changes is not None and not connection.user.is_admin:
        connection.send_error(msg["id"], "unauthorized", "Doar administratorii pot modifica denumirile locațiilor.")
        return
    if changes is not None:
        changes = {key: (value.strip() or None) if value is not None else None for key, value in changes.items()}
    try:
        aliases = await obtine_manager_aliasuri(hass).actualizeaza(changes, migrare=msg["migrate"])
    except Exception:
        _LOGGER.exception("Nu s-au putut accesa denumirile locațiilor")
        connection.send_error(msg["id"], "alias_storage_error", "Nu s-au putut accesa denumirile locațiilor.")
        return
    connection.send_result(msg["id"], {"aliases": aliases})


@websocket_api.websocket_command({vol.Required("type"): "utilitati_romania/distribution_supplier_links"})
@websocket_api.async_response
async def _websocket_distribution_supplier_links(hass, connection, msg):
    links = await async_incarca_asocieri_distributie(hass)
    connection.send_result(msg["id"], {"links": links})


@websocket_api.websocket_command({vol.Required("type"): "utilitati_romania/dashboard_payload"})
@websocket_api.async_response
async def _websocket_dashboard_payload(hass, connection, msg):
    domain_data = hass.data.get(DOMENIU, {})
    payload = domain_data.get("dashboard_facturi_payload")
    if not isinstance(payload, dict):
        payload = {"locatii": []}
    connection.send_result(msg["id"], payload)

@websocket_api.websocket_command({vol.Required("type"): "utilitati_romania/yellowgrid_dashboard"})
@websocket_api.async_response
async def _websocket_yellowgrid_dashboard(hass, connection, msg):
    connection.send_result(msg["id"], descriere_panou_yellowgrid(hass))


@websocket_api.websocket_command({
    vol.Required("type"): "utilitati_romania/premier_invoice_pdf",
    vol.Required("entry_id"): str,
    vol.Required("invoice_id"): str,
})
@websocket_api.async_response
async def _websocket_premier_invoice_pdf(hass, connection, msg):
    entry_id = msg["entry_id"]
    invoice_id = msg["invoice_id"]
    if not re.fullmatch(r"[0-9]{1,32}", invoice_id):
        connection.send_error(msg["id"], "invalid_invoice", "Identificatorul facturii este invalid")
        return

    coordinator = hass.data.get(DOMENIU, {}).get(entry_id)
    if (
        not isinstance(coordinator, CoordonatorUtilitatiRomania)
        or coordinator.cheie_furnizor != "premier_energy"
        or coordinator.data is None
        or not any(
            str(f.id_factura) == invoice_id
            and bool((f.date_brute or {}).get("exista_pdf"))
            for f in coordinator.data.facturi
        )
    ):
        connection.send_error(msg["id"], "invoice_not_found", "Factura nu aparține contului selectat sau nu are PDF")
        return

    api = getattr(coordinator.client, "api", None)
    if api is None:
        connection.send_error(msg["id"], "provider_unavailable", "Clientul Premier Energy nu este disponibil")
        return
    try:
        pdf = await api.async_descarca_factura(invoice_id)
    except Exception:
        _LOGGER.exception("Premier Energy: descărcarea PDF a eșuat pentru intrarea %s", entry_id)
        connection.send_error(msg["id"], "download_failed", "Nu s-a putut descărca factura de la furnizor")
        return
    connection.send_result(msg["id"], {
        "filename": f"premier-energy-factura-{invoice_id}.pdf",
        "content_base64": base64.b64encode(pdf).decode("ascii"),
    })


def _slug_legacy(text: str | None) -> str:
    value = str(text or "cont").lower()
    return "".join(ch if ch.isalnum() else "_" for ch in value).strip("_")[:100] or "cont"




def _mesaj_eroare_engie(data) -> str | None:
    if not isinstance(data, dict):
        return None

    mesaje: list[str] = []

    def adauga(value) -> None:
        if value in (None, "") or isinstance(value, bool):
            return
        text = str(value).strip()
        if text and text.lower() not in {"true", "false", "none", "null"} and text not in mesaje:
            mesaje.append(text)

    errors = data.get("errors")
    if isinstance(errors, dict):
        for cheie in ("erori", "error", "message", "errorMessage", "description"):
            adauga(errors.get(cheie))
        for value in errors.values():
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        for cheie in ("erori", "error", "message", "errorMessage", "description"):
                            adauga(item.get(cheie))
                    else:
                        adauga(item)
    elif isinstance(errors, list):
        for item in errors:
            if isinstance(item, dict):
                for cheie in ("erori", "error", "message", "errorMessage", "description"):
                    adauga(item.get(cheie))
            else:
                adauga(item)
    else:
        adauga(errors)

    for cheie in ("message", "error_description", "error", "detail", "title"):
        adauga(data.get(cheie))

    return "; ".join(mesaje) if mesaje else None


def _engie_index_ascuns(raw: dict) -> bool:
    if not isinstance(raw, dict):
        return False
    index_data = raw.get("index") if isinstance(raw.get("index"), dict) else {}
    installations = index_data.get("installations") if isinstance(index_data.get("installations"), list) else []
    for item in installations:
        if isinstance(item, dict) and item.get("hide_index") is True:
            return True
    return bool(index_data.get("hide_index") is True)


def _engie_cauta_in_date_index(data, chei: tuple[str, ...]) -> str:
    """Cauta recursiv o valoare tehnica ENGIE in datele brute/index."""
    if isinstance(data, dict):
        for cheie in chei:
            valoare = data.get(cheie)
            if valoare not in (None, ""):
                return str(valoare).strip()
        for valoare in data.values():
            if isinstance(valoare, (dict, list)):
                gasit = _engie_cauta_in_date_index(valoare, chei)
                if gasit:
                    return gasit
    elif isinstance(data, list):
        for item in data:
            gasit = _engie_cauta_in_date_index(item, chei)
            if gasit:
                return gasit
    return ""


def _engie_date_tehnice_index(raw_or_cont, cont=None) -> tuple[str, str, str]:
    """Extrage datele necesare pentru transmiterea indexului ENGIE.

    In raspunsurile ENGIE, installation_number poate veni in datele principale ale
    locului de consum sau in raspunsul dedicat pentru index, de obicei in
    index.installations[0].installation_number. Din acest motiv cautarea este
    intentionat mai toleranta si recursiva.
    """
    if cont is None and not isinstance(raw_or_cont, dict):
        cont = raw_or_cont
        raw = getattr(cont, "date_brute", None) or {}
    else:
        raw = raw_or_cont if isinstance(raw_or_cont, dict) else {}

    poc = (
        str(raw.get("poc") or raw.get("poc_number") or raw.get("pocNumber") or "").strip()
        or _engie_cauta_in_date_index(raw, ("poc_number", "pocNumber", "poc"))
    )
    division = (
        str(raw.get("division") or raw.get("utility") or "").strip().lower()
        or _engie_cauta_in_date_index(raw, ("division", "utility", "type")).lower()
        or str(getattr(cont, "tip_serviciu", None) or getattr(cont, "tip_utilitate", None) or "gaz").strip().lower()
    )
    installation = (
        str(raw.get("installation_number") or raw.get("installationNumber") or "").strip()
        or _engie_cauta_in_date_index(
            raw,
            (
                "installation_number",
                "installationNumber",
                "installation",
                "installation_id",
                "installationId",
                "installationNo",
                "installation_no",
            ),
        )
    )
    return poc, division or "gaz", installation


def _engie_are_date_tehnice_index(raw_or_cont, cont=None) -> bool:
    poc, division, installation = _engie_date_tehnice_index(raw_or_cont, cont)
    return bool(poc and division and installation)


APA_CANAL_OBJECT_KEY_MAP = {
    "last_consumption": "ultimul_consum",
    "last_meter_reading": "ultimul_index",
    "current_balance": "sold_curent",
    "last_invoice": "ultima_factura",
    "last_payment": "ultima_plata",
}


def _safe_entity_id(domain: str, object_id: str) -> str:
    value = str(object_id or "").lower()

    replacements = {
        "ă": "a",
        "â": "a",
        "î": "i",
        "ș": "s",
        "ş": "s",
        "ț": "t",
        "ţ": "t",
    }
    for src, dst in replacements.items():
        value = value.replace(src, dst)

    normalized: list[str] = []
    for ch in value:
        if ch.isalnum() or ch == "_":
            normalized.append(ch)
        else:
            normalized.append("_")

    value = "".join(normalized)

    while "__" in value:
        value = value.replace("__", "_")

    value = value.strip("_")[:240] or "entitate"

    return f"{domain}.{value}"


async def _async_register_static_paths(hass: HomeAssistant) -> None:
    hass.data.setdefault(DOMENIU, {})
    if hass.data[DOMENIU].get("_static_paths_registered"):
        return

    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                "/utilitati_romania",
                hass.config.path("custom_components", "utilitati_romania", "www"),
                cache_headers=False,
            )
        ]
    )

    hass.data[DOMENIU]["_static_paths_registered"] = True


def _async_register_dashboard_panel(hass: HomeAssistant) -> None:
    hass.data.setdefault(DOMENIU, {})
    if hass.data[DOMENIU].get("_dashboard_panel_registered"):
        return

    try:
        from homeassistant.components.frontend import async_register_built_in_panel
    except Exception:
        _LOGGER.exception("Nu am putut importa funcția de înregistrare a panoului frontend")
        return

    try:
        async_register_built_in_panel(
            hass,
            component_name="custom",
            sidebar_title="Utilități România",
            sidebar_icon="mdi:receipt-text-outline",
            frontend_url_path="utilitati-romania",
            require_admin=False,
            config={
                "_panel_custom": {
                    "name": "utilitati-romania-panel",
                    "module_url": _PANEL_RESOURCE_URL,
                },
                "domain": DOMENIU,
                "summary_entity": "sensor.administrare_integrare_facturi_utilitati",
            },
        )
        hass.data[DOMENIU]["_dashboard_panel_registered"] = True
    except Exception:
        _LOGGER.exception("Nu am putut înregistra panoul Utilități România")


async def _extract_lovelace_resource_urls_from_storage(hass: HomeAssistant) -> set[str]:
    storage_path = Path(hass.config.path(".storage", "lovelace_resources"))
    if not storage_path.exists():
        return set()

    def _read_file() -> dict | list:
        try:
            return json.loads(storage_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    raw = await asyncio.to_thread(_read_file)

    items = []
    if isinstance(raw, dict):
        data = raw.get("data")
        if isinstance(data, dict):
            maybe_items = data.get("items")
            if isinstance(maybe_items, list):
                items = maybe_items
        elif isinstance(raw.get("items"), list):
            items = raw.get("items") or []

    urls: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if isinstance(url, str) and url.strip():
            urls.add(url.strip())

    return urls


def _frontend_resource_matches(url: str, base_url: str) -> bool:
    clean_url = (url or "").strip()
    return clean_url == base_url or clean_url.startswith(f"{base_url}?")


def _storage_lovelace_mode_likely(hass: HomeAssistant) -> bool:
    return (
        Path(hass.config.path(".storage", "lovelace_resources")).exists()
        or Path(hass.config.path(".storage", "lovelace_dashboards")).exists()
        or Path(hass.config.path(".storage", "lovelace")).exists()
    )


def _resource_registered_in_memory(hass: HomeAssistant, url: str) -> bool:
    lovelace_data = hass.data.get("lovelace")
    if not isinstance(lovelace_data, dict):
        return False

    resources = lovelace_data.get("resources")
    if resources is None:
        return False

    try:
        items = resources.async_items()
    except Exception:
        return False

    for item in items:
        if not isinstance(item, dict):
            continue
        item_url = item.get("url")
        if isinstance(item_url, str) and item_url.strip() == url:
            return True

    return False


async def _async_notify_missing_lovelace_resource(hass: HomeAssistant) -> None:
    hass.data.setdefault(DOMENIU, {})

    if hass.data[DOMENIU].get("_resource_notification_checked"):
        return

    hass.data[DOMENIU]["_resource_notification_checked"] = True

    if _resource_registered_in_memory(hass, _LOVELACE_RESOURCE_URL) or _resource_registered_in_memory(hass, _LOVELACE_RESOURCE_BASE_URL):
        persistent_notification.async_dismiss(hass, _LOVELACE_NOTIFICATION_ID)
        return

    stored_urls = await _extract_lovelace_resource_urls_from_storage(hass)
    if any(_frontend_resource_matches(url, _LOVELACE_RESOURCE_BASE_URL) for url in stored_urls):
        persistent_notification.async_dismiss(hass, _LOVELACE_NOTIFICATION_ID)
        return

    if not _storage_lovelace_mode_likely(hass):
        return

    persistent_notification.async_create(
        hass,
        (
            "Cardul Lovelace pentru **Utilități România** este livrat deja de integrare, "
            "dar resursa frontend nu este încă adăugată în dashboard.\n\n"
            "**Adaugă această resursă:**\n"
            f"`{_LOVELACE_RESOURCE_URL}`\n\n"
            "**Type:** `module`\n\n"
            "Pași:\n"
            "Settings → Dashboards → Resources → Add Resource"
        ),
        title="Utilități România",
        notification_id=_LOVELACE_NOTIFICATION_ID,
    )


def _async_get_admin_entry(hass: HomeAssistant) -> ConfigEntry | None:
    for existing_entry in hass.config_entries.async_entries(DOMENIU):
        if existing_entry.data.get(CONF_FURNIZOR) == FURNIZOR_ADMIN_GLOBAL:
            return existing_entry
    return None


async def _async_ensure_admin_entry(hass: HomeAssistant, source_entry: ConfigEntry) -> None:
    if _async_get_admin_entry(hass) is not None:
        return

    lock = hass.data[DOMENIU].setdefault("_admin_entry_lock", asyncio.Lock())
    async with lock:
        if _async_get_admin_entry(hass) is not None:
            return

        user_input = {
            "utilizator": str(
                source_entry.options.get(
                    "utilizator",
                    source_entry.data.get("utilizator", ""),
                )
            ).strip(),
            "cheie_licenta": (
                str(
                    source_entry.options.get(
                        "cheie_licenta",
                        source_entry.data.get("cheie_licenta", "TRIAL"),
                    )
                ).strip()
                or "TRIAL"
            ),
        }

        await hass.config_entries.flow.async_init(
            DOMENIU,
            context={"source": "admin_bootstrap"},
            data=user_input,
        )


async def _async_reload_all_entries(hass: HomeAssistant) -> None:
    for existing_entry in list(hass.config_entries.async_entries(DOMENIU)):
        if existing_entry.data.get(CONF_FURNIZOR) == FURNIZOR_ADMIN_GLOBAL:
            continue
        await hass.config_entries.async_reload(existing_entry.entry_id)


def _admin_notify_select_entity_id(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    registry = er.async_get(hass)
    unique_id = f"{entry.entry_id}_admin_dispozitiv_mobil_open_provider"
    return registry.async_get_entity_id("select", DOMENIU, unique_id)


def _provider_open_target(provider: str | None) -> dict[str, str] | None:
    key = str(provider or "").strip().lower()

    if key == "premier_energy":
        return {
            "mode": "url",
            "fallback": "https://my.premierenergy.ro/",
        }

    if key == "digi":
        return {
            "mode": "launch_app",
            "package_name": "ro.rcsrds.mydigi",
            "fallback": "https://www.digi.ro/my-account/invoices",
        }

    if key == "eon":
        return {
            "mode": "launch_app",
            "package_name": "ro.eon.myline",
            "fallback": "https://www.eon.ro/myline/login",
        }

    if key == "myelectrica":
        return {
            "mode": "launch_app",
            "package_name": "ro.tremend.electrica",
            "fallback": "https://myelectrica.ro/",
        }

    if key == "hidroelectrica":
        return {
            "mode": "launch_app",
            "package_name": "com.sew.hidroelectrica",
            "fallback": "https://client.hidroelectrica.ro/",
        }

    if key == "nova":
        return {
            "mode": "launch_app",
            "package_name": "com.nova.mobile",
            "fallback": "https://nova-energy.ro/",
        }

    if key == "apa_canal":
        return {
            "mode": "url",
            "fallback": "https://portal.apacansb.ro/sap/bc/ui5_ui5/sap/UMCUI5_MOBILE/",
        }

    if key == "deer":
        return {
            "mode": "url",
            "fallback": "https://datemasura.distributie-energie.ro/date_ee/do?action=loginForm",
        }

    if key == "ebloc":
        return {
            "mode": "launch_app",
            "package_name": "com.xisoft.ebloc.ro",
            "fallback": "https://www.e-bloc.ro/",
        }

    if key == "orange":
        return {
            "mode": "launch_app",
            "package_name": "com.orange.contultauorange",
            "fallback": "https://www.orange.ro/myaccount/",
        }

    if key == "rervest":
        return {
            "mode": "url",
            "fallback": "https://rervest.ro/contul-meu/",
        }

    if key == "aquatim":
        return {
            "mode": "launch_app",
            "package_name": "com.aquatim.dev",
            "fallback": "https://self.aquatim.ro/",
        }

    if key == "retim":
        return {
            "mode": "url",
            "fallback": "https://retim.ro/contul-meu/",
        }

    if key == "comprest":
        return {
            "mode": "url",
            "fallback": "https://client.comprest.ro/",
        }

    if key == "apa_oradea":
        return {
            "mode": "url",
            "fallback": "https://plataonline.apaoradea.ro/",
        }

    if key == "aparegio":
        return {
            "mode": "url",
            "fallback": "https://aparegio.emsys.ro/CUSTOMER_PORTAL/login.jsp",
        }

    if key == "polaris":
        return {
            "mode": "url",
            "fallback": "https://my.polaris.ro/Login.aspx",
        }

    if key == "hidro_prahova":
        return {
            "mode": "url",
            "fallback": "https://www.client-hph.ro/index.php?action=login",
        }

    return None


def _async_ensure_services(hass: HomeAssistant) -> None:
    if hass.data[DOMENIU].get("_services_registered"):
        return

    async def _async_handle_reload_all(call: ServiceCall) -> None:
        await _async_reload_all_entries(hass)

    async def _async_handle_open_provider(call: ServiceCall) -> None:
        provider = str(call.data.get("provider") or "").strip().lower()
        target = _provider_open_target(provider)
        if not target:
            persistent_notification.async_create(
                hass,
                f"Nu există încă o destinație configurată pentru furnizorul **{provider or '-'}**.",
                title="Utilități România",
                notification_id="utilitati_romania_open_provider_missing_target",
            )
            return

        admin_entry = _async_get_admin_entry(hass)
        if admin_entry is None:
            persistent_notification.async_create(
                hass,
                "Nu există intrarea de administrare a integrării.",
                title="Utilități România",
                notification_id="utilitati_romania_open_provider_missing_admin",
            )
            return

        selected_notify_service = str(admin_entry.options.get(CONF_MOBILE_NOTIFY_SERVICE) or "").strip()
        select_entity_id = _admin_notify_select_entity_id(hass, admin_entry)
        if (not selected_notify_service or selected_notify_service == "none") and select_entity_id:
            selected_state = hass.states.get(select_entity_id)
            selected_notify_service = str(selected_state.state if selected_state else "").strip()

        if not selected_notify_service or selected_notify_service == "none":
            persistent_notification.async_create(
                hass,
                (
                    "Selectează mai întâi un dispozitiv mobil în secțiunea **Administrare integrare** "
                    "→ **Dispozitiv mobil pentru deschidere furnizori**."
                ),
                title="Utilități România",
                notification_id="utilitati_romania_open_provider_missing_device",
            )
            return

        notify_services = hass.services.async_services().get("notify", {})
        if selected_notify_service not in notify_services:
            persistent_notification.async_create(
                hass,
                (
                    f"Serviciul de notificare **notify.{selected_notify_service}** nu mai este disponibil. "
                    "Alege din nou dispozitivul mobil în Administrare integrare."
                ),
                title="Utilități România",
                notification_id="utilitati_romania_open_provider_invalid_device",
            )
            return

        if target.get("mode") == "launch_app" and target.get("package_name"):
            try:
                await hass.services.async_call(
                    "notify",
                    selected_notify_service,
                    {
                        "message": "command_launch_app",
                        "data": {
                            "package_name": target["package_name"],
                        },
                    },
                    blocking=True,
                )
                return
            except Exception:
                _LOGGER.exception("Nu am putut lansa aplicația pentru furnizorul %s", provider)

        fallback = target.get("fallback")
        if fallback:
            try:
                await hass.services.async_call(
                    "notify",
                    selected_notify_service,
                    {
                        "message": "command_activity",
                        "data": {
                            "intent_action": "android.intent.action.VIEW",
                            "intent_uri": fallback,
                        },
                    },
                    blocking=True,
                )
                return
            except Exception:
                _LOGGER.exception("Nu am putut deschide fallback-ul web pentru furnizorul %s", provider)

        persistent_notification.async_create(
            hass,
            (
                f"Nu am putut deschide furnizorul **{provider}** pe dispozitivul selectat. "
                "Verifică aplicația Home Assistant Companion și permisiunile de notificare."
            ),
            title="Utilități România",
            notification_id="utilitati_romania_open_provider_failed",
        )

    async def _async_handle_set_invoice_status(call: ServiceCall) -> None:
        entry_id = str(call.data.get("entry_id") or "").strip()
        provider = str(call.data.get("provider") or "").strip().lower()
        status = str(call.data.get("status") or "").strip().lower()

        if not entry_id or not provider:
            raise ValueError("entry_id și provider sunt obligatorii.")

        if status not in {"paid", "clear"}:
            raise ValueError("status trebuie să fie paid sau clear.")

        ok = await async_seteaza_status_manual_factura(
            hass,
            entry_id=entry_id,
            furnizor=provider,
            id_cont=call.data.get("id_cont"),
            invoice_id=call.data.get("invoice_id"),
            invoice_title=call.data.get("invoice_title"),
            issue_date=call.data.get("issue_date"),
            amount=call.data.get("amount"),
            currency=call.data.get("currency"),
            status=("paid" if status == "paid" else None),
        )
        if not ok:
            raise ValueError("Factura nu a putut fi identificată pentru marcarea manuală.")

        await hass.services.async_call(
            "homeassistant",
            "update_entity",
            {"entity_id": ["sensor.administrare_integrare_facturi_utilitati"]},
            blocking=False,
        )


    async def _async_handle_set_consumption_point_visibility(call: ServiceCall) -> None:
        ignored = bool(call.data.get("ignored", False))
        key = await async_seteaza_loc_consum_ignorat(
            hass,
            cheie=call.data.get("cheie"),
            entry_id=call.data.get("entry_id"),
            furnizor=call.data.get("provider") or call.data.get("furnizor"),
            id_cont=call.data.get("id_cont"),
            id_contract=call.data.get("id_contract"),
            locatie_cheie=call.data.get("locatie_cheie"),
            eticheta=call.data.get("eticheta") or call.data.get("label"),
            ignored=ignored,
        )
        if not key:
            raise ValueError("Locul de consum nu a putut fi identificat.")

        # Actualizăm doar agregatele locale, nu coordonatorii furnizorilor.
        admin = _async_get_admin_entry(hass)
        registry = er.async_get(hass)
        entity_ids = []
        for suffix, fallback in (
            ("locuri_consum_administrare", "sensor.administrare_integrare_locuri_consum_utilitati"),
            ("facturi_agregate", "sensor.administrare_integrare_facturi_utilitati"),
        ):
            entity_id = (
                registry.async_get_entity_id("sensor", DOMENIU, f"{admin.entry_id}_admin_{suffix}")
                if admin is not None else None
            ) or fallback
            if hass.states.get(entity_id) is not None:
                entity_ids.append(entity_id)
        if entity_ids:
            await hass.services.async_call(
                "homeassistant", "update_entity", {"entity_id": entity_ids}, blocking=True,
            )


    async def _async_handle_set_notification_preferences(call: ServiceCall) -> None:
        preferinte = {
            "facturi_noi": call.data.get("facturi_noi", True),
            "scadente": call.data.get("scadente", True),
            "indexuri": call.data.get("indexuri", True),
            "praguri_scadenta": call.data.get("praguri_scadenta", [5, 3, 1]),
        }
        await async_salveaza_preferinte_notificari(hass, preferinte)


    async def _async_handle_submit_reading(call: ServiceCall) -> None:
        provider = str(call.data.get("provider") or "").strip().lower()
        entry_id = str(call.data.get("entry_id") or "").strip()
        id_cont = str(call.data.get("id_cont") or "").strip()
        id_contract = str(call.data.get("id_contract") or "").strip()
        raw_value = call.data.get("value")

        if provider not in {"apa_canal", "engie", "hidro_prahova"}:
            raise ValueError("Serviciul de transmitere directă acceptă momentan doar furnizorii Apă Canal Sibiu, ENGIE și Hidro Prahova.")

        try:
            index_value = int(float(str(raw_value).replace(",", ".")))
        except (TypeError, ValueError, OverflowError) as err:
            raise ValueError("Valoarea indexului introdus nu este validă.") from err

        if provider == "hidro_prahova" and (float(str(raw_value).replace(",", ".")) != index_value or index_value > 99999999):
            raise ValueError("Introduceți un index întreg valid.")

        if index_value < 0:
            raise ValueError("Valoarea indexului introdus nu poate fi negativă.")

        # Nu selectăm prima intrare sau primul contract cu o adresă similară.
        coordonator = hass.data.get(DOMENIU, {}).get(entry_id)
        if (not entry_id or not isinstance(coordonator, CoordonatorUtilitatiRomania)
                or coordonator.data is None or coordonator.data.furnizor != provider):
            raise ValueError("Intrarea furnizorului nu este identificată în mod unic.")
        candidates = [
            cont for cont in coordonator.data.conturi
            if (not id_cont or str(cont.id_cont or "").strip() == id_cont)
            and (not id_contract or str(cont.id_contract or "").strip() == id_contract)
        ] if id_cont or id_contract else []
        cont_selectat = candidates[0] if len(candidates) == 1 else None

        if cont_selectat is None:
            nume_furnizor = {"engie": "ENGIE", "apa_canal": "Apă Canal Sibiu", "hidro_prahova": "Hidro Prahova"}[provider]
            raise ValueError(f"Nu am găsit contractul {nume_furnizor} pentru transmiterea indexului.")

        if provider == "hidro_prahova":
            from .button import _citire_permisa_curenta
            from .furnizori.hidro_prahova import EroareApiHidroPrahova, _debug_hph

            cont_id = str(cont_selectat.id_cont)
            if not _citire_permisa_curenta(coordonator, cont_id):
                raise ValueError("Perioada de transmitere Hidro Prahova nu este activă.")
            _debug_hph("index dashboard start")
            try:
                await coordonator.client.async_transmite_index(cont_id, index_value)
            except EroareApiHidroPrahova as err:
                _debug_hph("index dashboard eroare", eroare=type(err).__name__)
                raise ValueError(str(err)) from err
            _debug_hph("index dashboard confirmat")
            persistent_notification.async_create(
                hass,
                f"Indexul **{index_value}** a fost confirmat de portal.",
                title="Utilități România – Hidro Prahova",
                notification_id=f"utilitati_romania_hidro_prahova_trimite_index_{cont_id}",
            )
            await coordonator.async_request_refresh()
            return

        if provider == "engie":
            raw = getattr(cont_selectat, "date_brute", None) or {}
            poc, division, installation = _engie_date_tehnice_index(raw, cont_selectat)
            alias = getattr(cont_selectat, "nume", None) or getattr(cont_selectat, "adresa", None) or id_cont

            if not poc or not division or not installation:
                mesaj = "Nu am putut identifica datele tehnice necesare pentru transmiterea indexului ENGIE."
                persistent_notification.async_create(
                    hass,
                    mesaj,
                    title="Utilități România – ENGIE",
                    notification_id=f"utilitati_romania_engie_trimite_index_eroare_{getattr(cont_selectat, 'id_cont', id_cont)}",
                )
                raise ValueError(mesaj)

            if _engie_index_ascuns(raw):
                mesaj = "ENGIE nu permite transmiterea indexului pentru acest loc de consum în acest moment."
                persistent_notification.async_create(
                    hass,
                    mesaj,
                    title="Utilități România – ENGIE",
                    notification_id=f"utilitati_romania_engie_trimite_index_eroare_{getattr(cont_selectat, 'id_cont', id_cont)}",
                )
                raise ValueError(mesaj)

            api = getattr(coordonator.client, "api", None)
            transmitere = getattr(api, "async_transmite_index", None)
            if not callable(transmitere):
                mesaj = "Clientul ENGIE nu are disponibilă metoda de transmitere index."
                persistent_notification.async_create(
                    hass,
                    mesaj,
                    title="Utilități România – ENGIE",
                    notification_id=f"utilitati_romania_engie_trimite_index_eroare_{getattr(cont_selectat, 'id_cont', id_cont)}",
                )
                raise ValueError(mesaj)

            rezultat = await transmitere(poc, division, installation, index_value)
            if not isinstance(rezultat, dict):
                mesaj = "Transmiterea indexului ENGIE nu a returnat un răspuns valid."
                persistent_notification.async_create(
                    hass,
                    mesaj,
                    title="Utilități România – ENGIE",
                    notification_id=f"utilitati_romania_engie_trimite_index_eroare_{getattr(cont_selectat, 'id_cont', id_cont)}",
                )
                raise ValueError(mesaj)

            if rezultat.get("error") is True or int(rezultat.get("http_status") or 200) >= 400:
                mesaj = _mesaj_eroare_engie(rezultat) or "ENGIE a refuzat transmiterea indexului."
                persistent_notification.async_create(
                    hass,
                    mesaj,
                    title="Utilități România – ENGIE",
                    notification_id=f"utilitati_romania_engie_trimite_index_eroare_{getattr(cont_selectat, 'id_cont', id_cont)}",
                )
                raise ValueError(mesaj)

            await async_salveaza_citire(
                hass,
                "engie",
                getattr(cont_selectat, "id_cont", None),
                float(index_value),
                sursa="panel",
                extra={
                    "poc": poc,
                    "division": division,
                    "installation_number": installation,
                    "unitate": "m³" if division == "gaz" else "kWh",
                },
            )

            persistent_notification.async_create(
                hass,
                f"Indexul **{index_value}** a fost transmis cu succes pentru **{alias}**.",
                title="Utilități România – ENGIE",
                notification_id=f"utilitati_romania_engie_trimite_index_{getattr(cont_selectat, 'id_cont', id_cont)}",
            )
            await coordonator.async_request_refresh()
            return

        raw = getattr(cont_selectat, "date_brute", None) or {}
        window = raw.get("meter_reading_window") or {}
        registers = window.get("registers") or []
        registru = registers[0] if registers else {}

        contract_id = str(getattr(cont_selectat, "id_contract", None) or id_contract or "").strip()
        device_id = str(registru.get("device_id") or "").strip()
        register_id = str(registru.get("register_id") or "").strip()

        if not contract_id or not device_id or not register_id:
            raise ValueError("Nu am putut identifica datele tehnice necesare pentru transmiterea indexului Apă Canal Sibiu.")

        rezultat = await coordonator.client.async_transmite_index(
            contract_id,
            device_id,
            register_id,
            index_value,
        )
        if not isinstance(rezultat, dict):
            raise ValueError("Transmiterea indexului Apă Canal Sibiu nu a returnat un răspuns valid.")

        await async_salveaza_citire(
            hass,
            "apa_canal",
            getattr(cont_selectat, "id_cont", None),
            float(index_value),
            sursa="card",
            extra={
                "device_id": device_id,
                "register_id": register_id,
                "serie_contor": registru.get("serial_number"),
                "unitate": registru.get("unit"),
            },
        )

        persistent_notification.async_create(
            hass,
            f"Indexul **{index_value}** a fost transmis cu succes pentru **{getattr(cont_selectat, 'nume', None) or getattr(cont_selectat, 'adresa', None) or id_cont}**.",
            title="Utilități România – Apă Canal Sibiu",
            notification_id=f"utilitati_romania_apa_canal_trimite_index_{getattr(cont_selectat, 'id_cont', id_cont)}",
        )

        await coordonator.async_request_refresh()

    hass.services.async_register(DOMENIU, SERVICIU_RELOAD_ALL, _async_handle_reload_all)
    hass.services.async_register(DOMENIU, SERVICIU_OPEN_PROVIDER, _async_handle_open_provider)
    hass.services.async_register(DOMENIU, SERVICIU_SET_INVOICE_STATUS, _async_handle_set_invoice_status)
    hass.services.async_register(DOMENIU, SERVICIU_SUBMIT_READING, _async_handle_submit_reading)
    hass.services.async_register(DOMENIU, SERVICIU_SET_NOTIFICATION_PREFERENCES, _async_handle_set_notification_preferences)
    async def _async_handle_set_distribution_supplier_links(call: ServiceCall) -> None:
        links = call.data.get("links") or {}
        if not isinstance(links, dict):
            raise ValueError("Asocierile distribuitor-furnizor trebuie sa fie un obiect JSON.")
        await async_salveaza_asocieri_distributie(hass, links)

    hass.services.async_register(DOMENIU, SERVICIU_SET_CONSUMPTION_POINT_VISIBILITY, _async_handle_set_consumption_point_visibility)
    hass.services.async_register(DOMENIU, SERVICIU_SET_DISTRIBUTION_SUPPLIER_LINKS, _async_handle_set_distribution_supplier_links)
    websocket_api.async_register_command(hass, _websocket_location_aliases)
    websocket_api.async_register_command(hass, _websocket_distribution_supplier_links)
    websocket_api.async_register_command(hass, _websocket_dashboard_payload)
    websocket_api.async_register_command(hass, _websocket_yellowgrid_dashboard)
    websocket_api.async_register_command(hass, _websocket_premier_invoice_pdf)
    hass.data[DOMENIU]["_services_registered"] = True


def _async_remove_services_if_unused(hass: HomeAssistant) -> None:
    remaining = [e for e in hass.config_entries.async_entries(DOMENIU) if e.state is not None]
    if remaining:
        return
    if hass.services.has_service(DOMENIU, SERVICIU_RELOAD_ALL):
        hass.services.async_remove(DOMENIU, SERVICIU_RELOAD_ALL)
    if hass.services.has_service(DOMENIU, SERVICIU_OPEN_PROVIDER):
        hass.services.async_remove(DOMENIU, SERVICIU_OPEN_PROVIDER)
    if hass.services.has_service(DOMENIU, SERVICIU_SET_INVOICE_STATUS):
        hass.services.async_remove(DOMENIU, SERVICIU_SET_INVOICE_STATUS)
    if hass.services.has_service(DOMENIU, SERVICIU_SUBMIT_READING):
        hass.services.async_remove(DOMENIU, SERVICIU_SUBMIT_READING)
    if hass.services.has_service(DOMENIU, SERVICIU_SET_DISTRIBUTION_SUPPLIER_LINKS):
        hass.services.async_remove(DOMENIU, SERVICIU_SET_DISTRIBUTION_SUPPLIER_LINKS)
    if hass.services.has_service(DOMENIU, SERVICIU_SET_NOTIFICATION_PREFERENCES):
        hass.services.async_remove(DOMENIU, SERVICIU_SET_NOTIFICATION_PREFERENCES)
    if hass.services.has_service(DOMENIU, SERVICIU_SET_CONSUMPTION_POINT_VISIBILITY):
        hass.services.async_remove(DOMENIU, SERVICIU_SET_CONSUMPTION_POINT_VISIBILITY)
    hass.data[DOMENIU]["_services_registered"] = False


async def _async_cleanup_admin_registry_links(hass: HomeAssistant) -> None:
    """Curăță legăturile vechi de registry după mutarea grupărilor de facturi.

    Obiective:
    - păstrăm un singur device principal „Administrare integrare”
    - păstrăm un singur device „Grupare facturi”
    - scoatem aceste device-uri din secțiunile furnizorilor dacă au rămas legate acolo
    - ștergem entitățile vechi de grupare rămase pe device-ul principal de administrare
    """
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)

    admin_entry_ids = {
        existing_entry.entry_id
        for existing_entry in hass.config_entries.async_entries(DOMENIU)
        if existing_entry.data.get(CONF_FURNIZOR) == FURNIZOR_ADMIN_GLOBAL
    }
    if not admin_entry_ids:
        return

    admin_device_ids: set[str] = set()
    grouping_device_ids: set[str] = set()

    for device in device_registry.async_get_devices():
        identifiers = set(device.identifiers or set())

        for raw_identifier in identifiers:
            if not isinstance(raw_identifier, tuple) or len(raw_identifier) < 2:
                continue

            domain = raw_identifier[0]
            identifier = raw_identifier[1]

            if domain == DOMENIU and identifier in admin_entry_ids:
                admin_device_ids.add(device.id)

            if domain == DOMENIU and identifier == "grupare_facturi":
                grouping_device_ids.add(device.id)

    for device_id in admin_device_ids:
        for entity_entry in list(
            er.async_entries_for_device(
                entity_registry,
                device_id,
                include_disabled_entities=True,
            )
        ):
            if (
                entity_entry.platform == DOMENIU
                and entity_entry.domain == "text"
                and "_grupare_facturi" in str(entity_entry.unique_id)
            ):
                try:
                    entity_registry.async_remove(entity_entry.entity_id)
                except Exception:
                    continue

    protected_device_ids = admin_device_ids | grouping_device_ids

    for device_id in protected_device_ids:
        device = device_registry.async_get(device_id)
        if device is None:
            continue

        linked_entry_ids = set(getattr(device, "config_entries", set()) or set())
        for linked_entry_id in list(linked_entry_ids):
            if linked_entry_id in admin_entry_ids:
                continue

            has_entities_for_linked_entry = False
            for entity_entry in er.async_entries_for_device(
                entity_registry,
                device_id,
                include_disabled_entities=True,
            ):
                if entity_entry.config_entry_id == linked_entry_id:
                    has_entities_for_linked_entry = True
                    break

            if has_entities_for_linked_entry:
                continue

            try:
                device_registry.async_update_device(
                    device_id,
                    remove_config_entry_id=linked_entry_id,
                )
            except Exception:
                continue

    for device in device_registry.async_get_devices():
        if device.id in protected_device_ids:
            continue

        if device.name != "Administrare integrare":
            continue

        identifiers = set(device.identifiers or set())
        has_domain_identifier = any(
            isinstance(raw_identifier, tuple)
            and len(raw_identifier) >= 1
            and raw_identifier[0] == DOMENIU
            for raw_identifier in identifiers
        )
        if not has_domain_identifier:
            continue

        entities = list(
            er.async_entries_for_device(
                entity_registry,
                device.id,
                include_disabled_entities=True,
            )
        )

        if not entities:
            try:
                device_registry.async_remove_device(device.id)
            except Exception:
                pass
            continue

        removable = True
        for entity_entry in entities:
            if not (
                entity_entry.platform == DOMENIU
                and entity_entry.domain == "text"
                and "_grupare_facturi" in str(entity_entry.unique_id)
            ):
                removable = False
                break

        if not removable:
            continue

        for entity_entry in entities:
            try:
                entity_registry.async_remove(entity_entry.entity_id)
            except Exception:
                continue

        try:
            device_registry.async_remove_device(device.id)
        except Exception:
            continue


async def _async_actualizeaza_senzorii_licentei(hass: HomeAssistant) -> None:
    async_dispatcher_send(hass, SIGNAL_LICENTA_ACTUALIZATA)


async def _async_verifica_licenta_la_pornire(hass: HomeAssistant, entry: ConfigEntry) -> None:
    try:
        rezultat = await async_verifica_licenta(hass, entry)
        if rezultat.valida or not rezultat.eroare_conectare:
            await async_salveaza_licenta_in_intrare(hass, entry, rezultat)
            await _async_actualizeaza_senzorii_licentei(hass)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Verificarea licenței la pornire a eșuat: %s", err)


def _async_register_apa_alba_pdf_view(hass: HomeAssistant) -> None:
    hass.data.setdefault(DOMENIU, {})
    if hass.data[DOMENIU].get("_apa_alba_pdf_view_registered"):
        return
    from .apa_alba_pdf import VizualizareFacturaApaAlba
    hass.http.register_view(VizualizareFacturaApaAlba(hass))
    hass.data[DOMENIU]["_apa_alba_pdf_view_registered"] = True


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    hass.data.setdefault(DOMENIU, {})
    _async_ensure_services(hass)
    _async_schedule_admin_reload_after_start(hass)
    await async_incarca_grupari_facturi(hass)
    await async_incarca_statusuri_facturi_manuale(hass)
    await async_incarca_locuri_ignorate(hass)
    await _async_register_static_paths(hass)
    _async_register_apa_alba_pdf_view(hass)
    _async_register_dashboard_panel(hass)
    await _async_notify_missing_lovelace_resource(hass)
    return True




def _nume_curat_apa_brasov_din_coordonator(entry: ConfigEntry, coordonator: CoordonatorUtilitatiRomania) -> str | None:
    if entry.data.get(CONF_FURNIZOR) != "apa_brasov" or coordonator.data is None:
        return None
    conturi = getattr(coordonator.data, "conturi", []) or []
    if not conturi:
        return None
    cont = conturi[0]
    nume = str(getattr(cont, "nume", None) or "").strip()
    if not nume:
        return None
    if nume.lower().startswith("selector"):
        return "Apă Brașov"
    return f"Apă Brașov - {nume}"


async def _async_curata_device_uri_ppc(hass: HomeAssistant, entry: ConfigEntry) -> None:
    device_registry = dr.async_get(hass)
    prefix = f"{entry.entry_id}_ppc_"

    for device in device_registry.async_get_devices():
        identifiers = set(device.identifiers or set())
        este_device_ppc = any(
            isinstance(identifier, tuple)
            and len(identifier) >= 2
            and identifier[0] == DOMENIU
            and str(identifier[1]).startswith(prefix)
            for identifier in identifiers
        )
        if not este_device_ppc or getattr(device, "serial_number", None) is None:
            continue

        try:
            device_registry.async_update_device(device.id, serial_number=None)
        except Exception:
            _LOGGER.debug(
                "Nu am putut elimina numărul de serie moștenit pentru device-ul PPC %s",
                device.id,
                exc_info=True,
            )


async def _async_curata_intrare_apa_brasov(hass: HomeAssistant, entry: ConfigEntry, coordonator: CoordonatorUtilitatiRomania) -> None:
    nume_curat = _nume_curat_apa_brasov_din_coordonator(entry, coordonator)
    if not nume_curat:
        return

    date_noi = dict(entry.data)
    cont = (getattr(coordonator.data, "conturi", []) or [None])[0]
    if cont is not None:
        date_noi[CONF_PREMISE_LABEL] = str(getattr(cont, "nume", None) or date_noi.get(CONF_PREMISE_LABEL) or "").strip()
        id_cont = str(getattr(cont, "id_cont", None) or "").strip()
        if id_cont:
            date_noi[CONF_ACCOUNT_ID] = id_cont
            date_noi[CONF_CONTRACT_ID] = id_cont

    if entry.title != nume_curat or date_noi != dict(entry.data):
        hass.config_entries.async_update_entry(entry, title=nume_curat, data=date_noi)

    device_registry = dr.async_get(hass)
    for device in device_registry.async_get_devices():
        if (DOMENIU, entry.entry_id) not in set(device.identifiers or set()):
            continue
        try:
            device_registry.async_update_device(device.id, name=nume_curat)
        except TypeError:
            # Versiunile mai vechi de Home Assistant pot să nu permită setarea numelui aici.
            pass
        except Exception:
            _LOGGER.debug("Nu am putut actualiza numele device-ului Apă Brașov", exc_info=True)

async def _async_migrare_v3(hass, entry, snapshot):
    """Migrează numai identificatorii vechi, păstrând entity_id și device ID."""
    provider = entry.data.get(CONF_FURNIZOR)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    entities = list(er.async_entries_for_config_entry(registry, entry.entry_id))
    if provider == "myelectrica":
        by_slug = {}
        for cont in snapshot.conturi:
            alias = alias_loc_myelectrica(cont.nume, cont.adresa, cont.id_cont)
            slug = slug_loc_myelectrica(cont.id_cont, alias, cont.adresa)
            by_slug.setdefault(f"{entry.entry_id}_myelectrica_{slug}_trimite_index", []).append(cont)
        for entity in entities:
            if entity.domain != "button" or entity.platform != DOMENIU:
                continue
            candidates = by_slug.get(entity.unique_id, [])
            if not candidates:
                continue
            device = devices.async_get(entity.device_id) if entity.device_id else None
            if device:
                candidates = [c for c in candidates if
                    (DOMENIU, f"{entry.entry_id}_myelectrica_{c.id_cont}") in device.identifiers]
            if len(candidates) != 1:
                _LOGGER.warning("Migrare buton myElectrica ambiguă; nu se asociază automat")
                continue
            target = f"{entry.entry_id}_myelectrica_{candidates[0].id_cont}_trimite_index"
            if target != entity.unique_id and not registry.async_get_entity_id("button", DOMENIU, target):
                registry.async_update_entity(entity.entity_id, new_unique_id=target)
        return
    if provider != "orange":
        return
    from .furnizori.orange import _id_abonat_orange, _mascheaza_numar_in_text
    from .grupare_facturi import async_salveaza_grupari_facturi
    from .locuri_ignorate import async_salveaza_locuri_ignorate, construieste_cheie_loc_consum
    from .facturi_status_manual import async_salveaza_statusuri_facturi_manuale

    candidates = [(str(c.date_brute.get("msisdn") or ""), _id_abonat_orange(c.date_brute), c)
                  for c in snapshot.conturi]
    targets = [target for _, target, _ in candidates]
    mapping = {old: (target, cont) for old, target, cont in candidates
               if old and target and old != target and targets.count(target) == 1}
    if not mapping:
        return
    await async_incarca_grupari_facturi(hass)
    await async_incarca_locuri_ignorate(hass)
    await async_incarca_statusuri_facturi_manuale(hass)
    cache = hass.data[DOMENIU]
    for old, (target, cont) in mapping.items():
        old_prefix = f"{entry.entry_id}_orange_{old}"
        new_prefix = f"{entry.entry_id}_orange_{target}"
        cont.id_cont = target
        cont.nume = _mascheaza_numar_in_text(cont.nume, old)
        cont.adresa = _mascheaza_numar_in_text(cont.adresa, old) or None
        device = devices.async_get_device(identifiers={(DOMENIU, old_prefix)})
        if device and not devices.async_get_device(identifiers={(DOMENIU, new_prefix)}):
            identifiers = (set(device.identifiers) - {(DOMENIU, old_prefix)}) | {(DOMENIU, new_prefix)}
            devices.async_update_device(device.id, new_identifiers=identifiers, name=f"Orange - {cont.nume}")
        for entity in entities:
            if entity.platform != DOMENIU or not entity.unique_id.startswith(old_prefix + "_"):
                continue
            new = new_prefix + entity.unique_id[len(old_prefix):]
            if not registry.async_get_entity_id(entity.domain, DOMENIU, new):
                registry.async_update_entity(entity.entity_id, new_unique_id=new)
        for invoice in snapshot.facturi:
            if invoice.id_cont == old:
                invoice.id_cont = target
                invoice.titlu = _mascheaza_numar_in_text(invoice.titlu, old)
                if invoice.id_factura == f"orange_{old}_ultima":
                    invoice.id_factura = f"orange_{target}_ultima"
        for consum in snapshot.consumuri:
            if consum.id_cont == old:
                consum.id_cont = target
                if isinstance(consum.valoare, str) and consum.cheie == "nume_abonament":
                    consum.valoare = _mascheaza_numar_in_text(consum.valoare, old)
        def move(values, previous, current):
            if previous in values:
                values.setdefault(current, values.pop(previous))
        prefix = f"{entry.entry_id}:orange:"
        move(cache["_grupari_facturi"], prefix + old, prefix + target)
        move(cache["_locuri_consum_ignorate"],
             construieste_cheie_loc_consum(entry.entry_id, "orange", old),
             construieste_cheie_loc_consum(entry.entry_id, "orange", target))
        values = cache["_status_facturi_manual"]
        for key in list(values):
            if key.startswith(prefix + old + ":"):
                suffix = key[len(prefix + old + ":"):]
                if suffix == f"orange_{old}_ultima":
                    suffix = f"orange_{target}_ultima"
                move(values, key, prefix + target + ":" + suffix)
    await async_salveaza_grupari_facturi(hass)
    await async_salveaza_locuri_ignorate(hass)
    await async_salveaza_statusuri_facturi_manuale(hass)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrează o singură dată credențialele și identificatorii vechi."""
    if entry.version != 1:
        return False
    if entry.minor_version >= 3:
        return True
    data = dict(entry.data)
    options = dict(entry.options)
    hass.data.setdefault(DOMENIU, {})
    snapshot = await _async_load_startup_snapshot(hass, entry.entry_id)
    if entry.minor_version < 2:
        for key in ("utilizator", "parola"):
            if key in options:
                data[key] = options.pop(key)
        if snapshot is not None:
            await _migrare_unique_ids(hass, entry, snapshot)
    if data.get(CONF_FURNIZOR) in {"orange", "myelectrica"}:
        if snapshot is not None:
            await _async_migrare_v3(hass, entry, snapshot)
            await _async_save_startup_snapshot(hass, entry.entry_id, snapshot)
        else:
            data["_ur_migration_pending"] = True
    hass.config_entries.async_update_entry(entry, data=data, options=options, minor_version=3)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    pornire = time.monotonic()
    furnizor = str(entry.data.get(CONF_FURNIZOR) or "necunoscut")
    _log_temporar("[UR STARTUP DIAG] start entry=%s furnizor=%s", entry.entry_id, furnizor)
    hass.data.setdefault(DOMENIU, {})

    etapa = time.monotonic()
    _async_ensure_services(hass)
    await async_incarca_grupari_facturi(hass)
    await async_incarca_statusuri_facturi_manuale(hass)
    await async_incarca_locuri_ignorate(hass)
    _log_temporar("[UR STARTUP DIAG] storage entry=%s durata=%.3fs", entry.entry_id, time.monotonic() - etapa)

    etapa = time.monotonic()
    await _async_register_static_paths(hass)
    _async_register_apa_alba_pdf_view(hass)
    _async_register_dashboard_panel(hass)
    await _async_notify_missing_lovelace_resource(hass)
    _log_temporar("[UR STARTUP DIAG] frontend entry=%s durata=%.3fs", entry.entry_id, time.monotonic() - etapa)

    if entry.data.get(CONF_FURNIZOR) == FURNIZOR_ADMIN_GLOBAL:
        hass.data[DOMENIU][entry.entry_id] = {"admin": True}
        await hass.config_entries.async_forward_entry_setups(entry, _ADMIN_PLATFORME)
        hass.async_create_task(_async_verifica_licenta_la_pornire(hass, entry))
        await _async_cleanup_admin_registry_links(hass)
        return True

    etapa = time.monotonic()
    await _async_ensure_admin_entry(hass, entry)
    _log_temporar("[UR STARTUP DIAG] admin entry=%s durata=%.3fs", entry.entry_id, time.monotonic() - etapa)

    coordonator = CoordonatorUtilitatiRomania(hass, entry)
    instantaneu_cache = await _async_load_startup_snapshot(hass, entry.entry_id)
    pornire_din_cache = instantaneu_cache is not None

    if pornire_din_cache:
        coordonator.async_set_updated_data(instantaneu_cache)
        _log_temporar(
            "[UR STARTUP DIAG] snapshot_persistent entry=%s furnizor=%s",
            entry.entry_id,
            furnizor,
        )
    else:
        # La prima configurare nu există încă un snapshot persistent. Entitățile
        # per loc de consum sunt create din topologia instantaneului, deci trebuie
        # să avem date reale înainte de încărcarea platformelor. Restarturile
        # ulterioare rămân rapide deoarece folosesc snapshotul persistent.
        try:
            await coordonator.async_config_entry_first_refresh()
        except (Exception, asyncio.CancelledError):
            await coordonator.async_inchide()
            raise
        if coordonator.data is not None:
            await _async_save_startup_snapshot(hass, entry.entry_id, coordonator.data)

    if entry.data.get("_ur_migration_pending") and coordonator.data is not None:
        await _async_migrare_v3(hass, entry, coordonator.data)
        await _async_save_startup_snapshot(hass, entry.entry_id, coordonator.data)
        migrated_data = dict(entry.data)
        migrated_data.pop("_ur_migration_pending", None)
        hass.config_entries.async_update_entry(entry, data=migrated_data)

    # Apă Brașov are separat un device de furnizor și device-uri pentru locații.
    # Nu modificăm automat titlul config entry-ului după datele primei locații,
    # deoarece asta redenumește greșit grupul furnizorului și poate produce duplicate
    # în device registry după mai multe beta-uri.
    etapa = time.monotonic()
    if furnizor == "ppc":
        await _async_curata_device_uri_ppc(hass, entry)
    _log_temporar("[UR STARTUP DIAG] migrari entry=%s durata=%.3fs", entry.entry_id, time.monotonic() - etapa)
    hass.data[DOMENIU][entry.entry_id] = coordonator
    etapa = time.monotonic()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORME)
    if furnizor == FURNIZOR_YELLOWGRID:
        coordonator.porneste_preturi_yellowgrid()
    _log_temporar("[UR STARTUP DIAG] platforme entry=%s durata=%.3fs", entry.entry_id, time.monotonic() - etapa)

    # Entitățile pentru „Grupare facturi” aparțin intrării globale de administrare.
    # Dacă un furnizor este adăugat după ce administrarea era deja încărcată,
    # adăugăm dinamic doar entitățile de grupare lipsă pentru acel furnizor.
    try:
        from .text import async_adauga_entitati_grupare_pentru_intrare

        await async_adauga_entitati_grupare_pentru_intrare(hass, entry.entry_id)
    except Exception:
        _LOGGER.exception(
            "Nu am putut adăuga entitățile de grupare facturi pentru %s",
            entry.title,
        )

    await _async_cleanup_admin_registry_links(hass)

    if pornire_din_cache:
        _async_schedule_startup_refresh(
            hass,
            entry,
            coordonator,
            snapshot_loaded=True,
            furnizor=furnizor,
        )

    _log_temporar("[UR STARTUP DIAG] final entry=%s furnizor=%s durata_totala=%.3fs", entry.entry_id, furnizor, time.monotonic() - pornire)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry.data.get(CONF_FURNIZOR) == FURNIZOR_ADMIN_GLOBAL:
        descarcat = await hass.config_entries.async_unload_platforms(entry, _ADMIN_PLATFORME)
        if descarcat:
            hass.data[DOMENIU].pop(entry.entry_id, None)
        _async_remove_services_if_unused(hass)
        return descarcat

    coordonator = hass.data.get(DOMENIU, {}).get(entry.entry_id)

    descarcat = await hass.config_entries.async_unload_platforms(entry, PLATFORME)
    if descarcat:
        if coordonator is not None:
            await coordonator.async_inchide()
        hass.data[DOMENIU].pop(entry.entry_id, None)
    _async_remove_services_if_unused(hass)
    return descarcat


def _async_schedule_admin_reload_after_start(hass: HomeAssistant) -> None:
    hass.data.setdefault(DOMENIU, {})
    if hass.data[DOMENIU].get("_admin_reload_after_start_registered"):
        return

    async def _reload_admin(_event) -> None:
        admin_entry = _async_get_admin_entry(hass)
        if admin_entry is not None:
            await hass.config_entries.async_reload(admin_entry.entry_id)

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _reload_admin)
    hass.data[DOMENIU]["_admin_reload_after_start_registered"] = True


def _migrare_senzori_hidro(entry_id: str, data) -> dict[str, tuple[str, str]]:
    from .sensor import SENZORI_CONT_HIDRO

    mapping: dict[str, tuple[str, str]] = {}
    for cont in data.conturi:
        alias_nou = alias_loc_consum(cont.nume, cont.adresa, cont.id_cont)
        slug_nou = slug_loc_consum(cont.id_cont, alias_nou, cont.adresa)
        old_slugs = {
            _slug_legacy(getattr(cont, "id_cont", None) or getattr(cont, "nume", None) or getattr(cont, "adresa", None)),
            build_provider_slug("hidro", getattr(cont, "adresa", None) or alias_nou, getattr(cont, "id_cont", None)),
            build_provider_slug("hidroelectrica", getattr(cont, "adresa", None) or alias_nou, getattr(cont, "id_cont", None)),
        }
        for descriere in SENZORI_CONT_HIDRO:
            new_unique = f"{entry_id}_hidro_{cont.id_cont}_{descriere.key}"
            new_object_id = f"hidro_{cont.id_cont}_{slug_nou}_{descriere.key}"
            mapping[new_unique] = (new_unique, new_object_id)
            mapping[f"{entry_id}_{slug_nou}_{descriere.key}"] = (new_unique, new_object_id)
            for old_slug in old_slugs:
                mapping[f"{entry_id}_hidro_{old_slug}_{descriere.key}"] = (new_unique, new_object_id)
                mapping[f"{entry_id}_{old_slug}_{descriere.key}"] = (new_unique, new_object_id)
    return mapping


def _migrare_senzori_eon(entry_id: str, data) -> dict[str, tuple[str, str]]:
    from .sensor import SENZORI_CONT_EON, SENZORI_CONT_EON_EXTINS, _an_curent_loc_eon

    mapping: dict[str, tuple[str, str]] = {}
    for cont in data.conturi:
        alias_nou = alias_loc_eon(cont.nume, cont.adresa, cont.id_cont)
        slug_nou = slug_loc_eon(cont.id_cont, alias_nou, cont.adresa)
        old_slugs = {
            _slug_legacy(getattr(cont, "id_cont", None) or getattr(cont, "nume", None) or "cont"),
            build_provider_slug("eon", getattr(cont, "adresa", None) or alias_nou, getattr(cont, "id_cont", None)),
            build_provider_slug("eon", getattr(cont, "nume", None) or alias_nou, getattr(cont, "id_cont", None)),
        }
        for descriere in SENZORI_CONT_EON:
            new_unique = f"{entry_id}_{slug_nou}_{descriere.key}"
            new_object_id = f"{slug_nou}_{descriere.key}"
            mapping[new_unique] = (new_unique, new_object_id)
            for old_slug in old_slugs:
                mapping[f"{entry_id}_eon_{old_slug}_{descriere.key}"] = (new_unique, new_object_id)
                mapping[f"{entry_id}_{old_slug}_{descriere.key}"] = (new_unique, new_object_id)
        an = _an_curent_loc_eon(cont)
        tip = getattr(cont, "tip_serviciu", None) or getattr(cont, "tip_utilitate", None) or "curent"
        for descriere in SENZORI_CONT_EON_EXTINS:
            suffix = an if descriere.key.startswith("arhiva_") else "base"
            if descriere.key == "arhiva_consum":
                object_suffix = f"arhiva_consum_{'gaz' if tip == 'gaz' else 'energie_electrica'}_{an}"
            elif descriere.key == "arhiva_index":
                object_suffix = f"arhiva_index_{'gaz' if tip == 'gaz' else 'energie_electrica'}_{an}"
            elif descriere.key == "arhiva_plati":
                object_suffix = f"arhiva_plati_{an}"
            else:
                object_suffix = descriere.key
            new_unique = f"{entry_id}_{slug_nou}_{descriere.key}_{suffix}"
            new_object_id = f"{slug_nou}_{object_suffix}"
            mapping[new_unique] = (new_unique, new_object_id)
            for old_slug in old_slugs:
                mapping[f"{entry_id}_eon_{old_slug}_{descriere.key}_{suffix}"] = (new_unique, new_object_id)
                mapping[f"{entry_id}_{old_slug}_{descriere.key}_{suffix}"] = (new_unique, new_object_id)
    return mapping


def _migrare_senzori_myelectrica(entry_id: str, data) -> dict[str, tuple[str, str]]:
    from .sensor import SENZORI_CONT_MYELECTRICA

    mapping: dict[str, tuple[str, str]] = {}
    for cont in data.conturi:
        alias_nou = alias_loc_myelectrica(cont.nume, cont.adresa, cont.id_cont)
        slug_nou = slug_loc_myelectrica(cont.id_cont, alias_nou, cont.adresa)
        alias_vechi = str(getattr(cont, "adresa", None) or "").split(",")[0].strip() or str(getattr(cont, "nume", None) or f"NLC {cont.id_cont}")
        old_slugs = {
            _slug_legacy(f"{cont.id_cont}_{alias_vechi}"),
            build_provider_slug("myelectrica", getattr(cont, "adresa", None) or alias_nou, getattr(cont, "id_cont", None)),
            build_provider_slug("myelectrica", getattr(cont, "nume", None) or alias_nou, getattr(cont, "id_cont", None)),
        }
        for descriere in SENZORI_CONT_MYELECTRICA:
            new_unique = f"{entry_id}_{slug_nou}_{descriere.key}"
            new_object_id = f"{slug_nou}_{descriere.key}"
            mapping[new_unique] = (new_unique, new_object_id)
            for old_slug in old_slugs:
                mapping[f"{entry_id}_myelectrica_{old_slug}_{descriere.key}"] = (new_unique, new_object_id)
                mapping[f"{entry_id}_{old_slug}_{descriere.key}"] = (new_unique, new_object_id)
    return mapping


def _migrare_senzori_deer(entry_id: str, data) -> dict[str, tuple[str, str]]:
    from .sensor import SENZORI_CONT_DEER

    mapping: dict[str, tuple[str, str]] = {}
    for cont in data.conturi:
        alias_nou = alias_loc_deer(cont.nume, cont.adresa, cont.id_cont)
        slug_nou = slug_loc_deer(cont.id_cont, alias_nou, cont.adresa)
        old_slugs = {
            _slug_legacy(f"{cont.id_cont}_{getattr(cont, 'adresa', None) or getattr(cont, 'nume', None) or ''}"),
            build_provider_slug("deer", getattr(cont, "adresa", None), getattr(cont, "id_cont", None)),
            build_provider_slug("deer", getattr(cont, "nume", None), getattr(cont, "id_cont", None)),
        }
        street_only = extract_street_slug(getattr(cont, "adresa", None), getattr(cont, "id_cont", None))
        if street_only:
            old_slugs.add(f"deer_loc_{street_only}")
            old_slugs.add(f"deer_{street_only}")
        for descriere in SENZORI_CONT_DEER:
            new_unique = f"{entry_id}_{slug_nou}_{descriere.key}"
            new_object_id = f"{slug_nou}_{descriere.key}"
            mapping[new_unique] = (new_unique, new_object_id)
            for old_slug in old_slugs:
                mapping[f"{entry_id}_{old_slug}_{descriere.key}"] = (new_unique, new_object_id)
    return mapping


def _migrare_senzori_apa_canal(entry, data) -> dict[str, tuple[str, str]]:
    from .sensor import SENZORI_APA_CANAL

    premise_label = str(entry.data.get(CONF_PREMISE_LABEL) or entry.title or "contract").strip()
    slug_nou = build_provider_slug("apa_canal_sibiu", premise_label, premise_label)
    old_slugs = {
        "apa_canal",
        build_provider_slug("apa_canal_sibiu", premise_label, premise_label),
        _slug_legacy(f"apa_canal_sibiu_{premise_label}"),
    }
    mapping: dict[str, tuple[str, str]] = {}
    for descriere in SENZORI_APA_CANAL:
        object_key = APA_CANAL_OBJECT_KEY_MAP.get(descriere.key, descriere.key)
        new_unique = f"{entry.entry_id}_{slug_nou}_{object_key}"
        new_object_id = f"{slug_nou}_{object_key}"
        mapping[new_unique] = (new_unique, new_object_id)
        mapping[f"{entry.entry_id}_apa_canal_{descriere.key}"] = (new_unique, new_object_id)
        for old_slug in old_slugs:
            mapping[f"{entry.entry_id}_{old_slug}_{descriere.key}"] = (new_unique, new_object_id)
    return mapping



def _migrare_senzori_ebloc(entry_id: str, data) -> dict[str, tuple[str, str]]:
    from .sensor import SENZORI_CONT_EBLOC

    mapping: dict[str, tuple[str, str]] = {}

    for cont in data.conturi:
        alias_nou = alias_loc_ebloc(cont.nume, cont.adresa, cont.id_cont, cont=cont)
        slug_nou = slug_loc_ebloc(cont.id_cont, alias_nou, cont.adresa, cont=cont)

        old_slugs = {
            _slug_legacy(getattr(cont, "id_cont", None) or getattr(cont, "nume", None) or getattr(cont, "adresa", None)),
            build_provider_slug("ebloc", getattr(cont, "adresa", None) or alias_nou, getattr(cont, "id_cont", None)),
            build_provider_slug("ebloc", getattr(cont, "nume", None) or alias_nou, getattr(cont, "id_cont", None)),
        }

        for descriere in SENZORI_CONT_EBLOC:
            new_unique = f"{entry_id}_ebloc_{cont.id_cont}_{descriere.key}"
            new_object_id = f"{slug_nou}_{descriere.key}"
            mapping[new_unique] = (new_unique, new_object_id)

            for old_slug in old_slugs:
                mapping[f"{entry_id}_ebloc_{old_slug}_{descriere.key}"] = (new_unique, new_object_id)
                mapping[f"{entry_id}_{old_slug}_{descriere.key}"] = (new_unique, new_object_id)

        numar_persoane_setare_unique = f"{entry_id}_ebloc_{cont.id_cont}_numar_persoane_setare"
        mapping[numar_persoane_setare_unique] = (
            numar_persoane_setare_unique,
            f"{slug_nou}_numar_persoane_setare",
        )

        trimite_numar_persoane_unique = f"{entry_id}_ebloc_{cont.id_cont}_trimite_numar_persoane"
        mapping[trimite_numar_persoane_unique] = (
            trimite_numar_persoane_unique,
            f"{slug_nou}_trimite_numar_persoane",
        )

    return mapping


def _cleanup_entitati_ebloc_scoase(registry, entry: ConfigEntry) -> None:
    """Șterge entitățile e-bloc scoase din modelul curent.

    Home Assistant păstrează în registry entitățile create anterior, chiar dacă platforma
    nu le mai creează. Pentru e-bloc, le eliminăm controlat după unique_id, ca să nu
    rămână senzori indisponibili după curățarea modelului de date.
    """
    chei_scoase = {
        "id_ultima_factura",
        "numar_facturi",
        "numar_plati",
        "valoare_ultima_factura",
        "sold_curent",
    }

    for entity_entry in list(er.async_entries_for_config_entry(registry, entry.entry_id)):
        if entity_entry.platform != DOMENIU or entity_entry.domain != "sensor":
            continue

        unique_id = str(entity_entry.unique_id or "")
        if f"{entry.entry_id}_ebloc_" not in unique_id:
            continue

        if any(unique_id.endswith(f"_{cheie}") for cheie in chei_scoase):
            try:
                registry.async_remove(entity_entry.entity_id)
            except Exception:
                continue



def _migrare_senzori_nova(entry_id: str, data) -> dict[str, tuple[str, str]]:
    from .sensor import SENZORI_REZUMAT, SENZORI_REZUMAT_FINANCIAR

    mapping: dict[str, tuple[str, str]] = {}
    conturi = data.conturi or []
    if len(conturi) == 1:
        slug = build_provider_slug("nova", getattr(conturi[0], "adresa", None), getattr(conturi[0], "id_cont", None))
    elif len(conturi) > 1:
        slug = "nova_multi"
    else:
        slug = "nova"
    for descriere in list(SENZORI_REZUMAT) + list(SENZORI_REZUMAT_FINANCIAR):
        new_unique = f"{entry_id}_{descriere.key}"
        new_object_id = f"{slug}_{descriere.key}"
        mapping[new_unique] = (new_unique, new_object_id)
    return mapping



async def _migrare_unique_ids(
    hass: HomeAssistant,
    entry: ConfigEntry,
    data: InstantaneuFurnizor,
) -> None:
    if not data:
        return

    furnizor = entry.data.get("furnizor")
    if furnizor == "hidroelectrica":
        mapping = _migrare_senzori_hidro(entry.entry_id, data)
    elif furnizor == "eon":
        mapping = _migrare_senzori_eon(entry.entry_id, data)
    elif furnizor == "myelectrica":
        mapping = _migrare_senzori_myelectrica(entry.entry_id, data)
    elif furnizor == "deer":
        mapping = _migrare_senzori_deer(entry.entry_id, data)
    elif furnizor == "apa_canal":
        mapping = _migrare_senzori_apa_canal(entry, data)
    elif furnizor == "nova":
        mapping = _migrare_senzori_nova(entry.entry_id, data)
    elif furnizor == "ebloc":
        mapping = _migrare_senzori_ebloc(entry.entry_id, data)
    else:
        return

    registry = er.async_get(hass)

    current_ids = {target[0] for target in mapping.values()}
    for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity_entry.platform != DOMENIU or entity_entry.unique_id in current_ids:
            continue
        mapped = mapping.get(entity_entry.unique_id)
        if not mapped:
            continue

        new_unique_id, _ = mapped
        if new_unique_id == entity_entry.unique_id:
            continue
        if registry.async_get_entity_id(entity_entry.domain, DOMENIU, new_unique_id):
            _LOGGER.warning("Migrare unique ID omisă: identificatorul destinație există deja")
            continue
        # Entity ID rămâne identic, inclusiv numele personalizat și istoricul.
        registry.async_update_entity(entity_entry.entity_id, new_unique_id=new_unique_id)

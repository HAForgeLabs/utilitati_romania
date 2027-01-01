from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.components import persistent_notification

from .coordonator import CoordonatorUtilitatiRomania
from .entitate import EntitateUtilitatiRomania
from .const import DOMENIU, CONF_FURNIZOR, FURNIZOR_ADMIN_GLOBAL, SERVICIU_RELOAD_ALL, SIGNAL_LICENTA_ACTUALIZATA
from .licentiere import (
    async_obtine_context_licenta,
    async_salveaza_licenta_globala,
    async_valideaza_licenta,
    async_consuma_cod_licenta_temporar,
    normalizeaza_cheia_licenta,
)
from .hidro_device import alias_loc_consum, info_device_hidro, slug_loc_consum
from .eon_device import alias_loc_eon, cheie_serviciu_eon, id_unic_eon, info_device_eon, slug_serviciu_loc_eon, tip_serviciu_eon
from .furnizori.hidroelectrica_helper import build_usage_entity, safe_get
from .myelectrica_device import alias_loc_myelectrica, info_device_myelectrica, slug_loc_myelectrica
from .ebloc_device import (
    alias_loc_ebloc,
    contor_ebloc_dupa_id,
    contoare_ebloc,
    index_ebloc_pentru_afisare,
    index_ebloc_pentru_server,
    info_device_ebloc,
    slug_contor_ebloc,
    slug_loc_ebloc,
)
from .engie_device import alias_loc_engie, info_device_engie, slug_loc_engie
from .retele_electrice_device import alias_loc_retele_electrice, info_device_retele_electrice, slug_loc_retele_electrice
from .naming import build_provider_slug
from .furnizori.apa_brasov import nume_scurt_locatie_apa_brasov
from .furnizori.retele_electrice import aplica_date_instantanee
from .exceptions import EroareAutentificare, EroareUtilitatiRomania

from .storage_citiri import async_salveaza_citire
from .premier_index_history import async_check_confirmation, async_record_confirmation

_LOGGER = logging.getLogger(__name__)



def _number_entity_id(hass, unique_id: str) -> str | None:
    return er.async_get(hass).async_get_entity_id("number", DOMENIU, unique_id) if hass is not None else None


def _number_state(hass, unique_id: str):
    entity_id = _number_entity_id(hass, unique_id)
    state = hass.states.get(entity_id) if entity_id else None
    if state is None or state.state in ("unknown", "unavailable"):
        raise HomeAssistantError("Entitatea de introducere a valorii nu este disponibilă pentru acest contract.")
    return state


def _index_control_attributes(entity, provider: str) -> dict:
    return {
        "furnizor": provider,
        "entry_id": entity.coordinator.intrare.entry_id,
        "id_cont": str(entity.cont.id_cont),
        "id_contract": getattr(entity.cont, "id_contract", None),
        "number_entity_id": _number_entity_id(entity.hass, entity._number_unique_id),
        "control_kind": "index",
    }


def _registre_eon(cont) -> list[dict]:
    raw = getattr(cont, "date_brute", None) or {}
    meter_index = raw.get("meter_index") or {}
    devices = ((meter_index.get("indexDetails") or {}).get("devices") or [])
    return [registru for device in devices for registru in (device.get("indexes") or []) if isinstance(registru, dict) and registru.get("ablbelnr")]


def _cont_eon_curent(coordonator: CoordonatorUtilitatiRomania, id_cont: str):
    data = getattr(coordonator, "data", None)
    for cont in getattr(data, "conturi", None) or []:
        if str(getattr(cont, "id_cont", "")) == str(id_cont):
            return cont
    return None


def _registre_eon_curente(coordonator: CoordonatorUtilitatiRomania, id_cont: str, fallback_cont=None) -> list[dict]:
    cont_curent = _cont_eon_curent(coordonator, id_cont)
    registre = _registre_eon(cont_curent) if cont_curent is not None else []
    if registre:
        return registre
    return _registre_eon(fallback_cont) if fallback_cont is not None else []


def _registre_eon_din_meter_index(meter_index: dict | None) -> list[dict]:
    if not isinstance(meter_index, dict):
        return []
    devices = ((meter_index.get("indexDetails") or {}).get("devices") or [])
    return [
        registru
        for device in devices
        if isinstance(device, dict)
        for registru in (device.get("indexes") or [])
        if isinstance(registru, dict) and registru.get("ablbelnr")
    ]


def _rol_registru_eon(registru: dict) -> str:
    return "injectie" if str(registru.get("code") or "").upper() == "P" else "consum"

def _cont_curent_dupa_id(coordonator: CoordonatorUtilitatiRomania, id_cont: str | None):
    data = getattr(coordonator, "data", None)
    conturi = getattr(data, "conturi", None) or []
    for cont in conturi:
        if getattr(cont, "id_cont", None) == id_cont:
            return cont
    return None


def _citire_permisa_curenta(coordonator: CoordonatorUtilitatiRomania, id_cont: str) -> bool:
    data = getattr(coordonator, "data", None)
    consumuri = getattr(data, "consumuri", None) or []
    for consum in consumuri:
        if getattr(consum, "id_cont", None) != id_cont:
            continue
        if getattr(consum, "cheie", None) not in {"citire_permisa", "citire_index_permisa"}:
            continue
        valoare = getattr(consum, "valoare", None)
        if isinstance(valoare, str):
            return valoare.strip().lower() in {"da", "true", "1", "yes", "on"}
        return bool(valoare)
    return False


def _fereastra_apa_canal(coordonator: CoordonatorUtilitatiRomania, id_cont: str) -> dict:
    data = getattr(coordonator, "data", None)
    conturi = getattr(data, "conturi", None) or []
    for cont in conturi:
        if getattr(cont, "id_cont", None) != id_cont:
            continue
        raw = getattr(cont, "date_brute", None) or {}
        return raw.get("meter_reading_window") or {}
    return {}


def _primul_registru_apa_canal(coordonator: CoordonatorUtilitatiRomania, id_cont: str) -> dict:
    registre = (_fereastra_apa_canal(coordonator, id_cont).get("registers") or [])
    return registre[0] if registre else {}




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


def _engie_date_index(raw: dict) -> dict:
    index_data = raw.get("index") if isinstance(raw.get("index"), dict) else {}
    if not isinstance(index_data, dict):
        return {}
    return index_data


def _engie_index_ascuns(raw: dict) -> bool:
    index_data = _engie_date_index(raw)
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
async def _async_actualizeaza_senzorii_licentei(hass: HomeAssistant) -> None:
    async_dispatcher_send(hass, SIGNAL_LICENTA_ACTUALIZATA)


def _admin_device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMENIU, entry.entry_id)},
        name="Administrare integrare",
        manufacturer="onitium",
        model="Utilitati Romania",
        entry_type=None,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    if entry.data.get(CONF_FURNIZOR) == FURNIZOR_ADMIN_GLOBAL:
        async_add_entities([ButonReloadToateSubintegrarile(entry), ButonAplicaLicenta(entry), ButonVerificaLicenta(entry)])
        return

    coordonator: CoordonatorUtilitatiRomania = hass.data[DOMENIU][entry.entry_id]
    entitati: list[ButtonEntity] = [ButonActualizareAcum(coordonator)]
    if coordonator.data and coordonator.data.furnizor == "hidroelectrica":
        for cont in coordonator.data.conturi:
            entitati.append(ButonTrimiteIndexHidro(coordonator, cont))
    elif coordonator.data and coordonator.data.furnizor == "premier_energy":
        for cont in coordonator.data.conturi:
            entitati.append(ButonTrimiteIndexPremier(coordonator, cont))
    elif coordonator.data and coordonator.data.furnizor == "eon":
        for cont in coordonator.data.conturi:
            registre = _registre_eon(cont)
            registru_principal = next((item for item in registre if _rol_registru_eon(item) != "injectie"), None)
            entitati.append(ButonTrimiteIndexEon(coordonator, cont, registru_principal))
    elif coordonator.data and coordonator.data.furnizor == "myelectrica":
        for cont in coordonator.data.conturi:
            raw = getattr(cont, "date_brute", None) or {}
            meter = raw.get("meter_list") or {}
            contoare = meter.get("to_Contor", []) or []
            are_contor = bool(contoare and (contoare[0].get("SerieContor") or ((contoare[0].get("to_Cadran") or [{}])[0].get("RegisterCode"))))
            if are_contor:
                entitati.append(ButonTrimiteIndexMyElectrica(coordonator, cont))
    elif coordonator.data and coordonator.data.furnizor == "hidro_prahova":
        for cont in coordonator.data.conturi:
            entitati.append(ButonTrimiteIndexHidroPrahova(coordonator, cont))
    elif coordonator.data and coordonator.data.furnizor == "apa_canal":
        for cont in coordonator.data.conturi:
            entitati.append(ButonTrimiteIndexApaCanal(coordonator, cont))
    elif coordonator.data and coordonator.data.furnizor == "engie":
        for cont in coordonator.data.conturi:
            raw = getattr(cont, "date_brute", None) or {}
            if raw.get("poc") and raw.get("division") and raw.get("installation_number"):
                entitati.append(ButonTrimiteIndexEngie(coordonator, cont))
    elif coordonator.data and coordonator.data.furnizor == "retele_electrice":
        for cont in coordonator.data.conturi:
            raw = getattr(cont, "date_brute", None) or {}
            if raw.get("suport_date_instantanee") is True:
                entitati.append(ButonSolicitaActualizareContorRetele(coordonator, cont))
                entitati.append(ButonIncarcaDateContorRetele(coordonator, cont))
    elif coordonator.data and coordonator.data.furnizor == "ebloc":
        entitati.append(ButonCurataSesiuniEbloc(coordonator))
        for cont in coordonator.data.conturi:
            entitati.append(ButonTrimiteNumarPersoaneEbloc(coordonator, cont))

        contoare_adaugate: set[tuple[str, str]] = set()

        def _adauga_butoane_index_ebloc_descoperite() -> None:
            data_curenta = coordonator.data
            if not data_curenta or data_curenta.furnizor != "ebloc":
                return

            entitati_noi: list[ButtonEntity] = []
            for cont in data_curenta.conturi:
                for contor in contoare_ebloc(cont):
                    id_contor = str(contor.get("id_contor") or "").strip()
                    if not id_contor:
                        continue
                    cheie = (str(cont.id_cont), id_contor)
                    if cheie in contoare_adaugate:
                        continue
                    contoare_adaugate.add(cheie)
                    entitati_noi.append(ButonTrimiteIndexEbloc(coordonator, cont, contor))

            if entitati_noi:
                async_add_entities(entitati_noi)

        async_add_entities(entitati)
        _adauga_butoane_index_ebloc_descoperite()
        entry.async_on_unload(
            coordonator.async_add_listener(_adauga_butoane_index_ebloc_descoperite)
        )
        return
    async_add_entities(entitati)


class ButonReloadToateSubintegrarile(ButtonEntity):
    _attr_icon = "mdi:reload-alert"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_admin_reload_all"
        self._attr_name = "Reload all subs"
        self._attr_device_info = _admin_device_info(entry)
        self._attr_entity_category = EntityCategory.CONFIG

    async def async_press(self) -> None:
        await self.hass.services.async_call(DOMENIU, SERVICIU_RELOAD_ALL, {}, blocking=True)


class ButonVerificaLicenta(ButtonEntity):
    _attr_icon = "mdi:shield-sync"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_admin_verifica_licenta"
        self._attr_name = "Verifică licență"
        self.entity_id = f"button.{DOMENIU}_verifica_licenta"
        self._attr_device_info = _admin_device_info(entry)
        self._attr_entity_category = EntityCategory.CONFIG

    async def async_press(self) -> None:
        utilizator, cheie, _storage = await async_obtine_context_licenta(self.hass, intrare=self._entry)
        if not utilizator:
            raise HomeAssistantError("Nu există încă un cont de licență asociat. Configurează mai întâi cel puțin un furnizor.")
        if not cheie:
            raise HomeAssistantError("Nu există un cod de licență salvat pentru verificare.")

        rezultat = await async_valideaza_licenta(self.hass, cheie, utilizator)

        if rezultat.eroare_conectare:
            mesaj = rezultat.mesaj or "Serverul de licență nu a putut fi contactat."
            persistent_notification.async_create(
                self.hass,
                f"Verificarea licenței nu a putut fi finalizată.\n\nMotiv: **{mesaj}**",
                title="Utilități România – Licență",
                notification_id="utilitati_romania_verifica_licenta",
            )
            raise HomeAssistantError(mesaj)

        await async_salveaza_licenta_globala(self.hass, cheie, utilizator, rezultat)
        await _async_actualizeaza_senzorii_licentei(self.hass)

        if rezultat.valida:
            mesaj = (
                "Licența a fost verificată cu succes.\n\n"
                f"- Status: **{rezultat.status}**\n"
                f"- Plan: **{rezultat.plan or '-'}**\n"
                f"- Expiră la: **{rezultat.expira_la or '-'}**"
            )
        else:
            mesaj = (
                "Licența a fost verificată, dar nu mai este validă.\n\n"
                f"- Status: **{rezultat.status}**\n"
                f"- Motiv: **{rezultat.mesaj or '-'}**\n\n"
                "Furnizorii pot rămâne indisponibili până la activarea unei licențe valide."
            )

        persistent_notification.async_create(
            self.hass,
            mesaj,
            title="Utilități România – Licență",
            notification_id="utilitati_romania_verifica_licenta",
        )


class ButonAplicaLicenta(ButtonEntity):
    _attr_icon = "mdi:key-chain-variant"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_admin_aplica_licenta"
        self._attr_name = "Aplică licență"
        self._attr_device_info = _admin_device_info(entry)
        self._attr_entity_category = EntityCategory.CONFIG

    async def async_press(self) -> None:
        valoare = async_consuma_cod_licenta_temporar(self.hass, self._entry.entry_id)
        if not valoare:
            raise HomeAssistantError("Introdu mai întâi un cod de licență nou.")
        cod = normalizeaza_cheia_licenta(valoare)

        utilizator, _cheie_curenta, _storage = await async_obtine_context_licenta(self.hass, intrare=self._entry)
        if not utilizator:
            raise HomeAssistantError("Nu există încă un cont de licență asociat. Configurează mai întâi cel puțin un furnizor.")

        notif_id = "utilitati_romania_aplica_licenta"
        rezultat = await async_valideaza_licenta(self.hass, cod, utilizator)

        if not rezultat.valida:
            mesaj = rezultat.mesaj or "Codul de licență nu a putut fi validat."
            persistent_notification.async_create(
                self.hass,
                f"Aplicarea licenței a eșuat.\n\nMotiv: **{mesaj}**",
                title="Utilități România – Licență",
                notification_id=notif_id,
            )
            raise HomeAssistantError(mesaj)

        await async_salveaza_licenta_globala(self.hass, cod, utilizator, rezultat)

        await _async_actualizeaza_senzorii_licentei(self.hass)

        persistent_notification.async_create(
            self.hass,
            (
                "Licența a fost actualizată cu succes.\n\n"
                f"- Plan: **{rezultat.plan or '-'}**\n"
                f"- Expiră la: **{rezultat.expira_la or '-'}**\n\n"
                "Senzorii de licență au fost actualizați fără reîncărcarea automată a furnizorilor. "
                "Dacă un furnizor era deja blocat de licență, folosește manual butonul „Reload all subs” sau reîncarcă integrarea din Home Assistant."
            ),
            title="Utilități România – Licență",
            notification_id=notif_id,
        )


class ButonActualizareAcum(EntitateUtilitatiRomania, ButtonEntity):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania) -> None:
        super().__init__(coordonator)
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_actualizare_acum"
        self._attr_name = "Actualizează acum"
        self._attr_icon = "mdi:refresh"


    async def async_press(self) -> None:
        await self.coordinator.async_request_refresh()


class _ButonContorReteleBaza(EntitateUtilitatiRomania, ButtonEntity):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont, *, actiune: str, nume: str, icon: str) -> None:
        super().__init__(coordonator)
        self.cont = cont
        alias = alias_loc_retele_electrice(cont.nume, cont.adresa, cont.id_cont)
        slug = slug_loc_retele_electrice(cont.id_cont, alias, cont.adresa)
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_retele_electrice_{cont.id_cont}_{actiune}"
        self._attr_name = nume
        self._attr_icon = icon
        self._attr_device_info = info_device_retele_electrice(coordonator.intrare.entry_id, cont)
        pod_object_id = str(cont.id_cont or "").strip().lower()
        self._attr_suggested_object_id = f"retele_electrice_{pod_object_id}_{slug}_{actiune}"
        self.entity_id = f"button.retele_electrice_{pod_object_id}_{slug}_{actiune}"

    @property
    def available(self) -> bool:
        cont = _cont_curent_dupa_id(self.coordinator, getattr(self.cont, "id_cont", None))
        raw = getattr(cont, "date_brute", None) or {}
        return cont is not None and raw.get("suport_date_instantanee") is True

    @property
    def extra_state_attributes(self):
        cont = _cont_curent_dupa_id(self.coordinator, getattr(self.cont, "id_cont", None)) or self.cont
        return {
            "pod": getattr(cont, "id_cont", None),
            "adresa": getattr(cont, "adresa", None),
            "tip_serviciu": getattr(cont, "tip_serviciu", None),
            "tip_utilitate": getattr(cont, "tip_utilitate", None),
        }


class ButonSolicitaActualizareContorRetele(_ButonContorReteleBaza):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont) -> None:
        super().__init__(
            coordonator,
            cont,
            actiune="solicita_actualizare_contor",
            nume="Solicită actualizare contor",
            icon="mdi:meter-electric-outline",
        )

    async def async_press(self) -> None:
        try:
            rezultat = await self.coordinator.client.async_solicita_actualizare_contor(self.cont.id_cont)
        except EroareUtilitatiRomania as err:
            raise HomeAssistantError(str(err)) from err

        secunde = int(rezultat.get("estimare_secunde") or 180)
        minute = max(1, round(secunde / 60))
        persistent_notification.async_create(
            self.hass,
            (
                "Cererea de actualizare a contorului a fost trimisă către Retele Electrice.\n\n"
                f"Portalul estimează aproximativ **{minute} minute** până la disponibilitatea noilor valori. "
                "După acest interval folosește butonul **Încarcă date contor**."
            ),
            title="Utilități România – Retele Electrice",
            notification_id=f"utilitati_romania_retele_actualizare_{self.cont.id_cont}",
        )


class ButonIncarcaDateContorRetele(_ButonContorReteleBaza):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont) -> None:
        super().__init__(
            coordonator,
            cont,
            actiune="incarca_date_contor",
            nume="Încarcă date contor",
            icon="mdi:download-circle-outline",
        )

    async def async_press(self) -> None:
        try:
            date_instantanee = await self.coordinator.client.async_incarca_date_contor(self.cont.id_cont)
        except EroareUtilitatiRomania as err:
            raise HomeAssistantError(str(err)) from err

        actualizat = aplica_date_instantanee(
            self.coordinator.data,
            self.cont.id_cont,
            date_instantanee,
        )
        if actualizat is not None:
            self.coordinator.async_set_updated_data(actualizat)

        ultima_actualizare = date_instantanee.get("ultima_actualizare") or "-"
        if date_instantanee.get("date_noi_disponibile") is False:
            mesaj = (
                "Noile date solicitate nu sunt încă disponibile.\n\n"
                "Au fost încărcate ultimele valori existente în portal, "
                f"generate la **{ultima_actualizare}**."
            )
        else:
            mesaj = (
                "Datele contorului au fost încărcate cu succes.\n\n"
                f"Ultima actualizare raportată de portal: **{ultima_actualizare}**."
            )
        persistent_notification.async_create(
            self.hass,
            mesaj,
            title="Utilități România – Retele Electrice",
            notification_id=f"utilitati_romania_retele_actualizare_{self.cont.id_cont}",
        )


class ButonTrimiteIndexHidro(EntitateUtilitatiRomania, ButtonEntity):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont) -> None:
        super().__init__(coordonator)
        self.cont = cont
        alias = alias_loc_consum(cont.nume, cont.adresa, cont.id_cont)
        slug = slug_loc_consum(cont.id_cont, alias, cont.adresa)
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_hidro_{cont.id_cont}_trimite_index"
        self._attr_name = f"Trimite index energie electrică {alias}"
        self._attr_icon = "mdi:send-circle"
        self._attr_device_info = info_device_hidro(coordonator.intrare.entry_id, cont)
        self._attr_suggested_object_id = f"hidro_{cont.id_cont}_{slug}_trimite_index"
        self.entity_id = f"button.hidro_{cont.id_cont}_{slug}_trimite_index"
        self._number_unique_id = f"{coordonator.intrare.entry_id}_hidro_{cont.id_cont}_index_energie_electrica"

    @property
    def _cont_actual(self):
        return _cont_curent_dupa_id(self.coordinator, getattr(self.cont, "id_cont", None)) or self.cont

    @property
    def available(self) -> bool:
        cont_existent = _cont_curent_dupa_id(self.coordinator, getattr(self.cont, "id_cont", None)) is not None
        return cont_existent and _citire_permisa_curenta(self.coordinator, self.cont.id_cont)

    @property
    def extra_state_attributes(self):
        return _index_control_attributes(self, "hidroelectrica")

    async def async_press(self) -> None:
        if not _citire_permisa_curenta(self.coordinator, self.cont.id_cont):
            raise HomeAssistantError("Perioada de transmitere a indexului nu este activă pentru acest loc de consum.")

        numar = _number_state(self.hass, self._number_unique_id)
        index_value = str(int(float(numar.state)))

        meta = self._cont_actual.date_brute or {}
        previous_payload = meta.get("previous_meter_read") or {}
        prev_data = safe_get(previous_payload, "result", "Data", default=[])
        if not prev_data or not isinstance(prev_data, list):
            raise ValueError("Nu există date anterioare pentru transmiterea indexului.")
        now_str = datetime.now().strftime("%d/%m/%Y")
        usage_entities = [
            build_usage_entity(reading, index_value, now_str)
            for reading in prev_data
            if isinstance(reading, dict)
        ]
        api = self.coordinator.client.api
        user_id = api.user_id or ""
        pod = meta.get("pod") or ""
        instalare = meta.get("instalare") or ""
        account_number = meta.get("account_number") or ""
        await api.async_get_meter_value(
            user_id=user_id,
            pod_value=pod,
            installation_number=instalare,
            account_number=account_number,
            usage_entity=usage_entities,
        )
        await api.async_submit_self_meter_read(
            user_id=user_id,
            pod_value=pod,
            installation_number=instalare,
            account_number=account_number,
            usage_entity=usage_entities,
        )

        await async_salveaza_citire(
            self.hass,
            "hidroelectrica",
            self.cont.id_cont,
            float(index_value),
        )

        await self.coordinator.async_request_refresh()


class ButonTrimiteIndexEon(EntitateUtilitatiRomania, ButtonEntity):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont, registru: dict | None = None) -> None:
        super().__init__(coordonator)
        self.cont = cont
        self.registru = registru or {}
        self._alias = alias_loc_eon(cont.nume, cont.adresa, cont.id_cont)
        self._tip = tip_serviciu_eon(cont)
        slug = slug_serviciu_loc_eon(cont)
        identificator = id_unic_eon(cont)
        eticheta = "gaz" if self._tip == "gaz" else "energie electrică"

        self._attr_unique_id = f"{coordonator.intrare.entry_id}_eon_{identificator}_trimite_index"
        self._attr_name = f"Trimite index {eticheta} {self._alias}"
        self._attr_suggested_object_id = f"{slug}_trimite_index"
        self.entity_id = f"button.{slug}_trimite_index"
        self._attr_icon = "mdi:send-circle"
        self._attr_device_info = info_device_eon(coordonator.intrare.entry_id, cont)

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        return {
            "furnizor": "eon",
            "id_cont": str(self.cont.id_cont),
            "mod_transmitere": "toate_registrele",
        }

    async def async_press(self) -> None:
        notif_id = f"utilitati_romania_eon_trimite_index_{self.cont.id_cont}"
        try:
            api = self.coordinator.client.api

            meter_index = await api.async_fetch_meter_index(self.cont.id_cont)
            if meter_index is None:
                if getattr(api, "reauth_required", False):
                    await self.coordinator.async_request_refresh()
                    raise HomeAssistantError(
                        "Sesiunea E.ON a expirat. Home Assistant va solicita reautentificarea."
                    )
                raise HomeAssistantError(
                    "Datele curente ale contorului E.ON nu au putut fi actualizate. "
                    "Reincearca transmiterea peste cateva momente."
                )

            registre = _registre_eon_din_meter_index(meter_index)
            if not registre:
                raise HomeAssistantError(
                    "E.ON nu a returnat registre active pentru acest loc de consum."
                )

            registru_entitati = er.async_get(self.hass)
            payload = []
            valori_afisare = []
            identificator = id_unic_eon(self.cont)

            for registru in registre:
                rol = _rol_registru_eon(registru)
                este_injectie = rol == "injectie"
                sufix = "_injectie" if este_injectie else ""
                number_unique_id = f"{self.coordinator.intrare.entry_id}_eon_{identificator}_index{sufix}"
                number_entity_id = registru_entitati.async_get_entity_id("number", DOMENIU, number_unique_id)
                numar = self.hass.states.get(number_entity_id) if number_entity_id else None
                eticheta = "energie livrată" if este_injectie else ("gaz" if self._tip == "gaz" else "consum")
                if not numar:
                    raise ValueError(f"Nu am găsit câmpul pentru indexul de {eticheta} aferent locației „{self._alias}”.")
                try:
                    valoare = int(float(numar.state))
                except (TypeError, ValueError) as err:
                    raise ValueError(f"Valoarea introdusă pentru {eticheta} nu este validă: {numar.state}") from err
                if valoare <= 0:
                    raise ValueError(f"Introdu o valoare validă pentru indexul de {eticheta}.")
                ablbelnr = registru.get("ablbelnr")
                if not ablbelnr:
                    raise ValueError(f"Nu s-a putut identifica registrul E.ON pentru {eticheta}.")
                payload.append({"ablbelnr": ablbelnr, "indexValue": valoare})
                valori_afisare.append(f"- {eticheta.capitalize()}: **{valoare}**")

            rezultat = await api.async_submit_meter_index(self.cont.id_cont, payload)
            if rezultat is None:
                if getattr(api, "reauth_required", False):
                    await self.coordinator.async_request_refresh()
                    raise HomeAssistantError(
                        "Sesiunea E.ON a expirat. Home Assistant va solicita reautentificarea."
                    )
                raise HomeAssistantError(
                    "Transmiterea către E.ON nu a primit un răspuns valid. "
                    "Dacă problema este temporară, reîncearcă peste câteva momente."
                )
            if isinstance(rezultat, dict) and rezultat.get("success") is False:
                raise ValueError(f"E.ON a refuzat transmiterea: {rezultat}")

            persistent_notification.async_create(
                self.hass,
                f"Indexurile pentru **{self._alias}** au fost confirmate de E.ON.\n\n" + "\n".join(valori_afisare),
                title="Utilități România – E.ON",
                notification_id=notif_id,
            )
            await self.coordinator.async_request_refresh()
        except Exception as err:
            persistent_notification.async_create(
                self.hass,
                f"Transmiterea indexurilor pentru **{self._alias}** a eșuat.\n\nMotiv: **{err}**",
                title="Utilități România – E.ON",
                notification_id=notif_id,
            )
            raise


class ButonTrimiteIndexMyElectrica(EntitateUtilitatiRomania, ButtonEntity):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont) -> None:
        super().__init__(coordonator)
        self.cont = cont
        alias = alias_loc_myelectrica(cont.nume, cont.adresa, cont.id_cont)
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_myelectrica_{cont.id_cont}_trimite_index"
        self._attr_name = f"Trimite index {alias}"
        self._attr_icon = "mdi:send-circle"
        self._attr_device_info = info_device_myelectrica(coordonator.intrare.entry_id, cont)
        self._number_unique_id = f"{coordonator.intrare.entry_id}_myelectrica_{cont.id_cont}_index_contor"

    @property
    def extra_state_attributes(self):
        return _index_control_attributes(self, "myelectrica")

    async def async_press(self) -> None:
        numar = _number_state(self.hass, self._number_unique_id)
        index_value = int(float(numar.state))
        cont = _cont_curent_dupa_id(self.coordinator, self.cont.id_cont)
        if cont is None:
            raise HomeAssistantError("Locul de consum nu mai este disponibil.")
        raw = getattr(cont, "date_brute", None) or {}
        serie_contor = raw.get("serie_contor") or raw.get("meter_list", {}).get("to_Contor", [{}])[0].get("SerieContor")
        register_code = raw.get("register_code")
        if not register_code:
            contoare = raw.get("meter_list", {}).get("to_Contor", []) or []
            if contoare:
                cadrane = contoare[0].get("to_Cadran", []) or []
                if cadrane:
                    register_code = cadrane[0].get("RegisterCode")
        if not serie_contor or not register_code:
            raise ValueError("Nu s-au putut identifica seria contorului sau codul registrului pentru myElectrica.")
        rezultat = await self.coordinator.client.api.async_set_index(self.cont.id_cont, serie_contor, register_code, index_value)
        if not isinstance(rezultat, dict):
            raise ValueError("Transmiterea indexului myElectrica a eșuat.")
        errors = rezultat.get("errors") or []
        if errors:
            mesaj = "; ".join(str(item.get("errorMessage") or item) for item in errors)
            raise ValueError(mesaj)
        persistent_notification.async_create(
            self.hass,
            f"Indexul a fost transmis cu succes pentru {alias_loc_myelectrica(self.cont.nume, self.cont.adresa, self.cont.id_cont)}.",
            title="myElectrica",
        )
        await self.coordinator.async_request_refresh()


class ButonTrimiteIndexApaCanal(EntitateUtilitatiRomania, ButtonEntity):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont) -> None:
        super().__init__(coordonator)
        self.cont = cont
        alias = str(cont.nume or cont.adresa or cont.id_cont or "contract").strip()
        eticheta = str(
            coordonator.intrare.data.get("premise_label")
            or coordonator.intrare.title
            or alias
        ).strip()
        slug = build_provider_slug("apa_canal_sibiu", eticheta, eticheta)
        self._alias = alias
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_apa_canal_{cont.id_cont}_trimite_index"
        self._attr_name = f"Trimite index {alias}"
        self._attr_icon = "mdi:send-circle"
        self._attr_suggested_object_id = f"{slug}_trimite_index"
        self.entity_id = f"button.{slug}_trimite_index"
        self._number_unique_id = f"{coordonator.intrare.entry_id}_apa_canal_{cont.id_cont}_index_de_transmis"


    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        return {
            **_index_control_attributes(self, "apa_canal"),
            "id_cont": getattr(self.cont, "id_cont", None),
            "id_contract": getattr(self.cont, "id_contract", None),
        }

    @property
    def available(self) -> bool:
        registru = _primul_registru_apa_canal(self.coordinator, self.cont.id_cont)
        return _citire_permisa_curenta(self.coordinator, self.cont.id_cont) and bool(registru.get("device_id") and registru.get("register_id"))

    async def async_press(self) -> None:
        stare_numar = _number_state(self.hass, self._number_unique_id)

        try:
            index_value = int(float(stare_numar.state))
        except (TypeError, ValueError) as err:
            raise HomeAssistantError("Valoarea indexului introdus nu este validă.") from err

        registru = _primul_registru_apa_canal(self.coordinator, self.cont.id_cont)
        device_id = str(registru.get("device_id") or "").strip()
        register_id = str(registru.get("register_id") or "").strip()
        contract_id = str(getattr(self.cont, "id_contract", None) or "").strip()

        if not contract_id or not device_id or not register_id:
            raise HomeAssistantError(
                "Nu am putut identifica datele tehnice necesare pentru transmiterea indexului Apă Canal Sibiu."
            )

        rezultat = await self.coordinator.client.async_transmite_index(
            contract_id,
            device_id,
            register_id,
            index_value,
        )
        if not isinstance(rezultat, dict):
            raise HomeAssistantError("Transmiterea indexului Apă Canal Sibiu nu a returnat un răspuns valid.")

        await async_salveaza_citire(
            self.hass,
            "apa_canal",
            self.cont.id_cont,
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
            self.hass,
            f"Indexul **{index_value}** a fost transmis cu succes pentru **{self._alias}**.",
            title="Utilități România – Apă Canal Sibiu",
            notification_id=f"utilitati_romania_apa_canal_trimite_index_{self.cont.id_cont}",
        )
        await self.coordinator.async_request_refresh()


class ButonTrimiteIndexEngie(EntitateUtilitatiRomania, ButtonEntity):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont) -> None:
        super().__init__(coordonator)
        self.cont = cont
        alias = alias_loc_engie(cont.nume, cont.adresa, cont.id_cont)
        slug = slug_loc_engie(cont.id_cont, alias, cont.adresa)
        self._alias = alias
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_engie_{cont.id_cont}_trimite_index"
        self._attr_name = f"Trimite index {alias}"
        self._attr_icon = "mdi:send-circle"
        self._attr_device_info = info_device_engie(coordonator.intrare.entry_id, cont)
        self._attr_suggested_object_id = f"engie_{cont.id_cont}_{slug}_trimite_index"
        self.entity_id = f"button.engie_{cont.id_cont}_{slug}_trimite_index"
        self._number_unique_id = f"{coordonator.intrare.entry_id}_engie_{cont.id_cont}_index_de_transmis"

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        poc, division, installation = _engie_date_tehnice_index(self.cont)
        return {
            **_index_control_attributes(self, "engie"),
            "id_cont": getattr(self.cont, "id_cont", None),
            "id_contract": getattr(self.cont, "id_contract", None),
            "poc": poc,
            "division": division,
            "installation_number": installation,
        }

    @property
    def available(self) -> bool:
        raw = getattr(self.cont, "date_brute", None) or {}
        return (
            _citire_permisa_curenta(self.coordinator, self.cont.id_cont)
            and not _engie_index_ascuns(raw)
            and _engie_are_date_tehnice_index(self.cont)
        )

    async def async_press(self) -> None:
        stare_numar = _number_state(self.hass, self._number_unique_id)

        try:
            index_value = int(float(stare_numar.state))
        except (TypeError, ValueError) as err:
            raise HomeAssistantError("Valoarea indexului introdus nu este validă.") from err

        raw = getattr(self.cont, "date_brute", None) or {}
        poc, division, installation = _engie_date_tehnice_index(raw, self.cont)

        if not poc or not division or not installation:
            mesaj = "Nu am putut identifica datele tehnice necesare pentru transmiterea indexului ENGIE."
            persistent_notification.async_create(
                self.hass,
                mesaj,
                title="Utilități România – ENGIE",
                notification_id=f"utilitati_romania_engie_trimite_index_eroare_{self.cont.id_cont}",
            )
            raise HomeAssistantError(mesaj)
        if not self.available:
            mesaj = "Perioada de transmitere a indexului ENGIE nu este activă pentru acest loc de consum."
            persistent_notification.async_create(
                self.hass,
                mesaj,
                title="Utilități România – ENGIE",
                notification_id=f"utilitati_romania_engie_trimite_index_eroare_{self.cont.id_cont}",
            )
            raise HomeAssistantError(mesaj)

        rezultat = await self.coordinator.client.api.async_transmite_index(poc, division, installation, index_value)
        if not isinstance(rezultat, dict):
            mesaj = "Transmiterea indexului ENGIE nu a returnat un răspuns valid."
            persistent_notification.async_create(
                self.hass,
                mesaj,
                title="Utilități România – ENGIE",
                notification_id=f"utilitati_romania_engie_trimite_index_eroare_{self.cont.id_cont}",
            )
            raise HomeAssistantError(mesaj)
        if rezultat.get("error") is True or int(rezultat.get("http_status") or 200) >= 400:
            mesaj = _mesaj_eroare_engie(rezultat) or "ENGIE a refuzat transmiterea indexului."
            persistent_notification.async_create(
                self.hass,
                mesaj,
                title="Utilități România – ENGIE",
                notification_id=f"utilitati_romania_engie_trimite_index_eroare_{self.cont.id_cont}",
            )
            raise HomeAssistantError(mesaj)

        await async_salveaza_citire(
            self.hass,
            "engie",
            self.cont.id_cont,
            float(index_value),
            sursa="card",
            extra={
                "poc": poc,
                "division": division,
                "installation_number": installation,
                "unitate": "m³" if division == "gaz" else "kWh",
            },
        )

        persistent_notification.async_create(
            self.hass,
            f"Indexul **{index_value}** a fost transmis cu succes pentru **{self._alias}**.",
            title="Utilități România – ENGIE",
            notification_id=f"utilitati_romania_engie_trimite_index_{self.cont.id_cont}",
        )
        await self.coordinator.async_request_refresh()


class ButonTrimiteIndexEbloc(EntitateUtilitatiRomania, ButtonEntity):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont, contor: dict) -> None:
        super().__init__(coordonator)
        self.cont = cont
        self.contor = contor
        self._id_contor = str(contor.get("id_contor") or "").strip()
        self._nume_contor = str(contor.get("nume") or self._id_contor or "Contor").strip()
        alias = alias_loc_ebloc(cont.nume, cont.adresa, cont.id_cont, cont=cont)
        slug_locatie = slug_loc_ebloc(cont.id_cont, alias, cont.adresa, cont=cont)
        slug_contor = slug_contor_ebloc(contor)
        self._number_unique_id = f"{coordonator.intrare.entry_id}_ebloc_{cont.id_cont}_{self._id_contor}_index_de_transmis"
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_ebloc_{cont.id_cont}_{self._id_contor}_trimite_index"
        self._attr_name = f"Trimite index {self._nume_contor} - {alias}"
        self._attr_icon = "mdi:send-circle"
        self._attr_device_info = info_device_ebloc(coordonator.hass, coordonator.intrare.entry_id, cont)
        self._attr_suggested_object_id = f"{slug_locatie}_{slug_contor}_trimite_index"
        self.entity_id = f"button.{slug_locatie}_{slug_contor}_trimite_index"

    def _contor_actual(self) -> dict | None:
        cont_actual = _cont_curent_dupa_id(self.coordinator, self.cont.id_cont)
        if cont_actual is None:
            return None
        return contor_ebloc_dupa_id(cont_actual, self._id_contor)

    @property
    def available(self) -> bool:
        return self._contor_actual() is not None and _citire_permisa_curenta(self.coordinator, self.cont.id_cont)

    @property
    def extra_state_attributes(self) -> dict[str, str | bool | None]:
        contor = self._contor_actual() or self.contor
        try:
            necesita_fotografie = (int(contor.get("flag") or 0) & 16) == 16
        except (TypeError, ValueError):
            necesita_fotografie = False
        return {
            "furnizor": "ebloc",
            "id_cont": str(self.cont.id_cont),
            "id_contor": self._id_contor,
            "nume_contor": self._nume_contor,
            "luna": str(contor.get("luna") or ""),
            "necesita_fotografie": necesita_fotografie,
        }

    async def async_press(self) -> None:
        notificare_id = (
            f"utilitati_romania_ebloc_trimite_index_{self.cont.id_cont}_{self._id_contor}"
        )
        alias = alias_loc_ebloc(
            self.cont.nume, self.cont.adresa, self.cont.id_cont, cont=self.cont
        )

        try:
            if not _citire_permisa_curenta(self.coordinator, self.cont.id_cont):
                raise HomeAssistantError(
                    "Perioada de transmitere a indexului e-bloc.ro nu este activă pentru acest apartament."
                )

            contor = self._contor_actual()
            if contor is None:
                raise HomeAssistantError(
                    "Contorul e-bloc.ro nu mai este disponibil în datele curente."
                )

            try:
                necesita_fotografie = (int(contor.get("flag") or 0) & 16) == 16
            except (TypeError, ValueError):
                necesita_fotografie = False
            if necesita_fotografie and not str(contor.get("guid") or "").strip():
                raise HomeAssistantError(
                    "Pentru acest contor e-bloc.ro este obligatorie o fotografie. "
                    "Indexul trebuie transmis din portalul sau aplicația e-bloc.ro."
                )

            registry = er.async_get(self.hass)
            entity_id = registry.async_get_entity_id("number", DOMENIU, self._number_unique_id)
            stare = self.hass.states.get(entity_id) if entity_id else None
            if not stare:
                raise HomeAssistantError(
                    "Nu am găsit câmpul pentru indexul de transmis al acestui contor e-bloc.ro."
                )
            try:
                valoare = round(float(stare.state), 3)
                index_server = index_ebloc_pentru_server(valoare)
            except (TypeError, ValueError) as err:
                raise HomeAssistantError(
                    f"Valoarea indexului e-bloc.ro nu este validă: {stare.state}"
                ) from err

            index_precedent = index_ebloc_pentru_afisare(contor.get("index_precedent"))
            if index_precedent is not None and valoare < index_precedent:
                raise HomeAssistantError(
                    f"Indexul introdus ({valoare:.3f}) este mai mic decât indexul precedent "
                    f"({index_precedent:.3f})."
                )

            luna = str(contor.get("luna") or "").strip()
            if not luna:
                raise HomeAssistantError(
                    "Nu am putut identifica luna de citire pentru acest contor e-bloc.ro."
                )

            await self.coordinator.client.async_trimite_index(
                self.cont.id_cont,
                luna=luna,
                id_contor=self._id_contor,
                nume_contor=self._nume_contor,
                index_server=index_server,
            )

            persistent_notification.async_create(
                self.hass,
                (
                    f"Indexul **{valoare:.3f}** pentru **{self._nume_contor}** "
                    f"a fost transmis cu succes la e-bloc.ro.\n\n"
                    f"Locație: **{alias}**"
                ),
                title="Utilități România – e-bloc.ro",
                notification_id=notificare_id,
            )
            await self.coordinator.async_request_refresh()
        except Exception as err:
            mesaj = str(err) or "Transmiterea indexului e-bloc.ro a eșuat."
            if isinstance(err, EroareAutentificare):
                # O acțiune de entitate nu pornește automat fluxul reauth din HA.
                self.coordinator.intrare.async_start_reauth(self.hass)
                mesaj += (
                    " Home Assistant va solicita reautentificarea. "
                    "După finalizare, verifică indexul în portal și reia manual transmiterea dacă este necesar."
                )
            persistent_notification.async_create(
                self.hass,
                (
                    f"Transmiterea indexului pentru **{self._nume_contor}** – **{alias}** "
                    f"a eșuat.\n\nMotiv: **{mesaj}**"
                ),
                title="Utilități România – e-bloc.ro",
                notification_id=notificare_id,
            )
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(mesaj) from err


class ButonCurataSesiuniEbloc(EntitateUtilitatiRomania, ButtonEntity):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania) -> None:
        super().__init__(coordonator)
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_ebloc_curata_sesiuni"
        self._attr_name = "Curăță sesiuni vechi"
        self._attr_icon = "mdi:account-cancel"
        self._attr_entity_category = EntityCategory.CONFIG

    async def async_press(self) -> None:
        curatare = getattr(self.coordinator.client, "async_curata_sesiuni_vechi", None)
        if not callable(curatare):
            raise HomeAssistantError("Clientul E-Bloc nu permite curățarea sesiunilor.")

        if getattr(self, "_curatare_in_derulare", False):
            persistent_notification.async_create(
                self.hass,
                "Curățarea sesiunilor E-Bloc este deja în derulare. Operațiunea poate dura câteva minute dacă portalul are multe sesiuni vechi.",
                title="Utilități România – E-Bloc",
                notification_id="utilitati_romania_ebloc_curata_sesiuni",
            )
            return

        self._curatare_in_derulare = True
        persistent_notification.async_create(
            self.hass,
            "Am pornit curățarea sesiunilor vechi E-Bloc. Operațiunea rulează în fundal și poate dura câteva minute dacă există multe sesiuni vechi. Vei primi o notificare la final.",
            title="Utilități România – E-Bloc",
            notification_id="utilitati_romania_ebloc_curata_sesiuni",
        )
        self.hass.async_create_task(self._async_curata_sesiuni_fundal())

    async def _async_curata_sesiuni_fundal(self) -> None:
        try:
            curatare = getattr(self.coordinator.client, "async_curata_sesiuni_vechi", None)
            if not callable(curatare):
                raise HomeAssistantError("Clientul E-Bloc nu permite curățarea sesiunilor.")

            rezultat = await asyncio.wait_for(curatare(), timeout=240)
            sterse = int(rezultat.get("sterse") or 0)
            esuate = int(rezultat.get("esuate") or 0)
            total = int(rezultat.get("total") or 0)

            mesaj = (
                "Curățarea sesiunilor E-Bloc a fost finalizată.\n\n"
                f"- Sesiuni găsite: **{total}**\n"
                f"- Sesiuni șterse: **{sterse}**\n"
                f"- Sesiuni păstrate: **{rezultat.get('pastrate', 0)}**\n"
                f"- Sesiuni neșterse: **{esuate}**\n"
                f"- Sesiuni rămase în portal: **{rezultat.get('ramase', 0)}**"
            )
            if esuate:
                mesaj += "\n\nUnele sesiuni nu au putut fi șterse. Poți reîncerca după un refresh al integrării."

            persistent_notification.async_create(
                self.hass,
                mesaj,
                title="Utilități România – E-Bloc",
                notification_id="utilitati_romania_ebloc_curata_sesiuni",
            )

            await self.coordinator.async_request_refresh()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Curățarea sesiunilor E-Bloc a eșuat: %s", err)
            persistent_notification.async_create(
                self.hass,
                f"Curățarea sesiunilor E-Bloc nu a putut fi finalizată complet: {err}",
                title="Utilități România – E-Bloc",
                notification_id="utilitati_romania_ebloc_curata_sesiuni",
            )
        finally:
            self._curatare_in_derulare = False


class ButonTrimiteNumarPersoaneEbloc(EntitateUtilitatiRomania, ButtonEntity):
    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont) -> None:
        super().__init__(coordonator)
        self.cont = cont
        alias = alias_loc_ebloc(cont.nume, cont.adresa, cont.id_cont, cont=cont)
        slug = slug_loc_ebloc(cont.id_cont, alias, cont.adresa, cont=cont)
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_ebloc_{cont.id_cont}_trimite_numar_persoane"
        self._attr_name = f"Trimite număr persoane - {alias}"
        self._attr_icon = "mdi:account-arrow-up"
        self._attr_device_info = info_device_ebloc(coordonator.hass, coordonator.intrare.entry_id, cont)
        self._attr_suggested_object_id = f"{slug}_trimite_numar_persoane"
        self.entity_id = f"button.{slug}_trimite_numar_persoane"
        self._number_unique_id = f"{coordonator.intrare.entry_id}_ebloc_{cont.id_cont}_numar_persoane_setare"

    @property
    def available(self) -> bool:
        data = getattr(self.coordinator, "data", None)
        if data is None:
            return False
        for consum in data.consumuri:
            if getattr(consum, "id_cont", None) == self.cont.id_cont and getattr(consum, "cheie", None) == "editare_persoane_permisa":
                return str(getattr(consum, "valoare", "")).lower() == "da"
        return False

    @property
    def extra_state_attributes(self):
        return {**_index_control_attributes(self, "ebloc"), "control_kind": "persons"}

    async def async_press(self) -> None:
        stare = _number_state(self.hass, self._number_unique_id)
        try:
            numar_persoane = int(float(stare.state))
        except (TypeError, ValueError) as err:
            raise HomeAssistantError("Valoarea pentru numărul de persoane nu este validă.") from err

        luna = None
        for consum in (getattr(self.coordinator.data, "consumuri", None) or []):
            if getattr(consum, "id_cont", None) == self.cont.id_cont and getattr(consum, "cheie", None) == "luna_setare_persoane":
                luna = getattr(consum, "valoare", None)
                break
        if not luna:
            raise HomeAssistantError("Nu am găsit luna pentru setarea numărului de persoane.")

        try:
            await self.coordinator.client.async_seteaza_numar_persoane(self.cont.id_cont, str(luna), numar_persoane)
        except EroareAutentificare as err:
            self.coordinator.intrare.async_start_reauth(self.hass)
            raise HomeAssistantError(
                "Sesiunea e-bloc.ro necesită reautentificare. După finalizare, "
                "verifică valoarea în portal înainte de a relua manual acțiunea."
            ) from err

        await self.coordinator.async_request_refresh()


class ButonTrimiteIndexPremier(EntitateUtilitatiRomania, ButtonEntity):
    _attr_icon = "mdi:send-circle"

    def __init__(self, coordonator: CoordonatorUtilitatiRomania, cont) -> None:
        super().__init__(coordonator)
        self.cont = cont
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_premier_{cont.id_cont}_trimite_index"
        self._attr_name = "Trimite index"
        self._attr_device_info = {
            "identifiers": {(DOMENIU, f"{coordonator.intrare.entry_id}_premier_energy_{cont.id_cont}")},
        }
        self._last_sent = None
        self._busy = False

    @property
    def extra_state_attributes(self):
        return {"furnizor": "premier_energy", "id_cont": self.cont.id_cont}

    @property
    def available(self) -> bool:
        data = getattr(self.coordinator, "data", None)
        for value in getattr(data, "consumuri", None) or []:
            if getattr(value, "id_cont", None) == self.cont.id_cont and getattr(value, "cheie", None) == "citire_permisa":
                return super().available and value.valoare is True
        return False

    async def async_press(self) -> None:
        if self._busy:
            raise HomeAssistantError("Premier Energy: transmitere deja în desfășurare")
        entity = _number_state(
            self.hass, f"{self.coordinator.intrare.entry_id}_premier_{self.cont.id_cont}_index_de_transmis"
        )
        try:
            value = float(entity.state)
            if not value.is_integer() or value < 0 or value > 99999999:
                raise ValueError
            index = int(value)
        except (TypeError, ValueError) as err:
            raise HomeAssistantError("Premier Energy: index invalid; introduceți un număr întreg") from err
        today = datetime.now().astimezone().date()
        if self._last_sent == (index, today) or await async_check_confirmation(
            self.hass, self.coordinator.intrare.entry_id, str(self.cont.id_cont), index, today
        ):
            raise HomeAssistantError("Premier Energy: același index a fost deja transmis astăzi")
        self._busy = True
        try:
            position = await self.coordinator.client.async_transmite_index(self.cont.id_cont, index)
            self._last_sent = (index, today)
            try:
                await async_record_confirmation(
                    self.hass, self.coordinator.intrare.entry_id, str(self.cont.id_cont),
                    index, today, position
                )
            except Exception:
                _LOGGER.exception("Premier Energy: index confirmat, dar protecția persistentă nu a putut fi salvată")
            try:
                await async_salveaza_citire(self.hass, "premier_energy", self.cont.id_cont, float(index), sursa="card", extra={"pozitie_confirmare": position})
            except Exception:
                _LOGGER.exception("Premier Energy: index confirmat, dar jurnalizarea locală a eșuat")
            persistent_notification.async_create(
                self.hass,
                f"Indexul **{index}** a fost înregistrat pentru **{self.cont.nume}** la poziția **{position}**.",
                title="Utilități România – Premier Energy",
                notification_id=f"utilitati_romania_premier_index_{self.cont.id_cont}",
            )
            try:
                await self.coordinator.async_request_refresh()
            except Exception:
                _LOGGER.exception("Premier Energy: index confirmat, dar actualizarea ulterioară a eșuat")
        except EroareUtilitatiRomania as err:
            raise HomeAssistantError(str(err)) from err
        finally:
            self._busy = False


class ButonTrimiteIndexHidroPrahova(EntitateUtilitatiRomania, ButtonEntity):
    _attr_icon = "mdi:send-circle"
    _attr_name = "Trimite index"

    def __init__(self, coordonator, cont):
        super().__init__(coordonator)
        from .sensor import info_device_hidro_prahova
        self.cont = cont
        self._attr_device_info = info_device_hidro_prahova(coordonator.intrare.entry_id, cont)
        baza = f"{coordonator.intrare.entry_id}_hidro_prahova_{cont.id_cont}"
        self._attr_unique_id = f"{baza}_trimite_index"
        self._number_unique_id = f"{baza}_index_de_transmis"

    @property
    def available(self):
        return super().available and _citire_permisa_curenta(self.coordinator, self.cont.id_cont)

    async def async_press(self):
        if not self.available:
            raise HomeAssistantError("Perioada de transmitere nu este activă.")
        entity_id = er.async_get(self.hass).async_get_entity_id("number", DOMENIU, self._number_unique_id)
        stare = self.hass.states.get(entity_id) if entity_id else None
        try:
            valoare = float(stare.state)
            if not valoare.is_integer() or not 0 <= valoare <= 99999999:
                raise ValueError()
            index = int(valoare)
        except (AttributeError, TypeError, ValueError) as err:
            raise HomeAssistantError("Introduceți un index întreg valid.") from err
        try:
            await self.coordinator.client.async_transmite_index(self.cont.id_cont, index)
        except Exception as err:
            from .furnizori.hidro_prahova import EroareApiHidroPrahova
            if isinstance(err, EroareApiHidroPrahova):
                raise HomeAssistantError(str(err)) from err
            raise
        persistent_notification.async_create(self.hass, f"Indexul **{index}** a fost confirmat de portal.", title="Utilități România – Hidro Prahova", notification_id=f"{self.unique_id}_rezultat")
        await self.coordinator.async_request_refresh()

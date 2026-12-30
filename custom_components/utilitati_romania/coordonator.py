from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import logging
import time
from typing import Any

from aiohttp import ClientSession, CookieJar
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession, async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CONF_DIGI_COOKIES,
    CONF_EBLOC_COOKIES,
    CONF_FURNIZOR,
    CONF_INTERVAL_ACTUALIZARE,
    CONF_RETELE_INTERVAL_DATE_INSTANTANEE,
    CONF_DATE_TOKEN_EON,
    CONF_PAROLA,
    CONF_UTILIZATOR,
    DOMENIU,
    IMPLICIT_RETELE_INTERVAL_DATE_INSTANTANEE_ORE,
    MAXIM_RETELE_INTERVAL_DATE_INSTANTANEE_ORE,
    MINIM_RETELE_INTERVAL_DATE_INSTANTANEE_ORE,
    SIGNAL_LICENTA_ACTUALIZATA,
    FURNIZOR_YELLOWGRID,
    CONF_YELLOWGRID_INTERVAL_MINUTES,
    IMPLICIT_YELLOWGRID_INTERVAL_MINUTES,
)
from .exceptions import EroareAutentificare, EroareConectare, EroareLicenta
from .furnizori.registru import obtine_clasa_furnizor
from .licentiere import (
    async_salveaza_licenta_in_intrare,
    async_verifica_licenta,
    valideaza_rezultat_licenta,
)
from .facturi_status_manual import construieste_cheie_status_factura
from .locuri_ignorate import construieste_cheie_loc_consum, este_loc_consum_ignorat
from .modele import InstantaneuFurnizor
from .naming import normalize_text
from .notificari import ManagerNotificari
from .storage_citiri import async_salveaza_citire, obtine_citire_cache

_LOGGER = logging.getLogger(__name__)


def _log_temporar(*_args, **_kwargs) -> None:
    return None







async def _async_actualizeaza_senzorii_licentei(hass: HomeAssistant) -> None:
    async_dispatcher_send(hass, SIGNAL_LICENTA_ACTUALIZATA)


class CoordonatorUtilitatiRomania(DataUpdateCoordinator[InstantaneuFurnizor]):
    def __init__(self, hass: HomeAssistant, intrare: ConfigEntry) -> None:
        self.hass = hass
        self.intrare = intrare
        self.cheie_furnizor: str = intrare.data[CONF_FURNIZOR]
        # Unele portaluri Scriptcase/ADF tin autentificarea strict in cookie-uri.
        # Pentru acestea nu folosim sesiunea globala Home Assistant, deoarece doua
        # config entry-uri ale aceluiasi furnizor pot ajunge sa imparta acelasi
        # cookie jar si sa citeasca datele altui cont.
        self._sesiune_dedicata = self.cheie_furnizor in {"apa_galati", "apa_alba", "eon", "deo", "retele_electrice", "premier_energy", "hidro_prahova", "apa_arad", "apa_brasov", "apa_oradea", "comprest", "polaris", "deer"}
        self.sesiune: ClientSession = (
            async_create_clientsession(
                hass,
                cookie_jar=CookieJar(unsafe=True),
            )
            if self._sesiune_dedicata
            else async_get_clientsession(hass)
        )
        self._manager_notificari = ManagerNotificari(hass)
        self._notificari_incarcate = False
        self._task_refresh_initial_deer: asyncio.Task[None] | None = None
        self._task_refresh_eon: asyncio.Task[None] | None = None
        self._task_actualizare_contor_retele: asyncio.Task[None] | None = None
        self._task_incarcare_initiala_contor_retele: asyncio.Task[None] | None = None
        self._lock_actualizare_contor_retele = asyncio.Lock()
        self._interval_date_instantanee_ore = self._normalizeaza_interval_date_instantanee(
            intrare.options.get(
                CONF_RETELE_INTERVAL_DATE_INSTANTANEE,
                intrare.data.get(
                    CONF_RETELE_INTERVAL_DATE_INSTANTANEE,
                    IMPLICIT_RETELE_INTERVAL_DATE_INSTANTANEE_ORE,
                ),
            )
        )

        interval_ore = intrare.options.get(
            CONF_INTERVAL_ACTUALIZARE,
            intrare.data.get(CONF_INTERVAL_ACTUALIZARE, 6),
        )

        clasa_furnizor = obtine_clasa_furnizor(self.cheie_furnizor)
        optiuni_furnizor = {**intrare.data, **intrare.options, CONF_UTILIZATOR: intrare.data[CONF_UTILIZATOR], CONF_PAROLA: intrare.data[CONF_PAROLA]}
        if self.cheie_furnizor == "ebloc":
            self._ebloc_cookie_persistat = intrare.data.get(CONF_EBLOC_COOKIES, [])
            optiuni_furnizor[CONF_EBLOC_COOKIES] = self._ebloc_cookie_persistat
        self.client = clasa_furnizor(
            sesiune=self.sesiune,
            utilizator=intrare.data[CONF_UTILIZATOR],
            parola=intrare.data[CONF_PAROLA],
            optiuni=optiuni_furnizor,
        )

        if self.cheie_furnizor == "digi":
            cookies = intrare.options.get(
                CONF_DIGI_COOKIES,
                intrare.data.get(CONF_DIGI_COOKIES, []),
            )
            if hasattr(self.client, "importa_cookies"):
                self.client.importa_cookies(cookies)

        if self.cheie_furnizor == FURNIZOR_YELLOWGRID:
            interval_minute = intrare.options.get(
                CONF_YELLOWGRID_INTERVAL_MINUTES,
                intrare.data.get(CONF_YELLOWGRID_INTERVAL_MINUTES, IMPLICIT_YELLOWGRID_INTERVAL_MINUTES),
            )
            interval_actualizare = timedelta(minutes=max(5, min(60, int(interval_minute))))
        else:
            interval_actualizare = timedelta(hours=interval_ore)

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMENIU}_{self.cheie_furnizor}",
            update_interval=interval_actualizare,
            config_entry=intrare,
        )

        self.coordonator_preturi = None
        self._task_preturi_initial = None
        if self.cheie_furnizor == FURNIZOR_YELLOWGRID:
            from .yellowgrid_coordonator_preturi import CoordonatorPreturiYellowGrid
            self.coordonator_preturi = CoordonatorPreturiYellowGrid(self)

        if self.cheie_furnizor == "eon":
            self._porneste_refresh_eon_in_fundal()
        if self.cheie_furnizor == "retele_electrice":
            self._porneste_actualizare_contor_retele_in_fundal()

    def porneste_preturi_yellowgrid(self) -> None:
        if self.coordonator_preturi is not None and self._task_preturi_initial is None:
            self._task_preturi_initial = self.hass.async_create_background_task(
                self.coordonator_preturi.async_refresh(), "utilitati_romania_yellowgrid_preturi_initial",
            )

    async def async_inchide(self) -> None:
        if self._task_preturi_initial is not None:
            self._task_preturi_initial.cancel()
            try:
                await self._task_preturi_initial
            except asyncio.CancelledError:
                pass
            finally:
                self._task_preturi_initial = None
        if self.coordonator_preturi is not None:
            await self.coordonator_preturi.async_shutdown()

        if self._task_refresh_initial_deer is not None:
            self._task_refresh_initial_deer.cancel()
            try:
                await self._task_refresh_initial_deer
            except asyncio.CancelledError:
                pass
            finally:
                self._task_refresh_initial_deer = None

        if self._task_refresh_eon is not None:
            self._task_refresh_eon.cancel()
            try:
                await self._task_refresh_eon
            except asyncio.CancelledError:
                pass
            finally:
                self._task_refresh_eon = None

        if self._task_incarcare_initiala_contor_retele is not None:
            self._task_incarcare_initiala_contor_retele.cancel()
            try:
                await self._task_incarcare_initiala_contor_retele
            except asyncio.CancelledError:
                pass
            finally:
                self._task_incarcare_initiala_contor_retele = None

        if self._task_actualizare_contor_retele is not None:
            self._task_actualizare_contor_retele.cancel()
            try:
                await self._task_actualizare_contor_retele
            except asyncio.CancelledError:
                pass
            finally:
                self._task_actualizare_contor_retele = None

        inchidere = getattr(self.client, "async_inchide", None)
        try:
            if callable(inchidere):
                await inchidere()
        finally:
            if self._sesiune_dedicata and not self.sesiune.closed:
                self.sesiune.detach()


    @staticmethod
    def _normalizeaza_interval_date_instantanee(value: Any) -> int:
        try:
            interval = int(float(value))
        except (TypeError, ValueError):
            interval = IMPLICIT_RETELE_INTERVAL_DATE_INSTANTANEE_ORE
        return max(
            MINIM_RETELE_INTERVAL_DATE_INSTANTANEE_ORE,
            min(MAXIM_RETELE_INTERVAL_DATE_INSTANTANEE_ORE, interval),
        )

    @property
    def interval_date_instantanee_ore(self) -> int:
        return self._interval_date_instantanee_ore

    async def async_seteaza_interval_date_instantanee(self, value: Any) -> None:
        interval = self._normalizeaza_interval_date_instantanee(value)
        self._interval_date_instantanee_ore = interval
        options = dict(self.intrare.options)
        options[CONF_RETELE_INTERVAL_DATE_INSTANTANEE] = interval
        self.hass.config_entries.async_update_entry(self.intrare, options=options)

        if self._task_actualizare_contor_retele is not None:
            self._task_actualizare_contor_retele.cancel()
            try:
                await self._task_actualizare_contor_retele
            except asyncio.CancelledError:
                pass
            finally:
                self._task_actualizare_contor_retele = None
        self._porneste_actualizare_contor_retele_in_fundal()

    def _porneste_incarcare_initiala_contor_retele_in_fundal(
        self,
        instantaneu: InstantaneuFurnizor,
    ) -> None:
        if self.cheie_furnizor != "retele_electrice":
            return
        if (
            self._task_incarcare_initiala_contor_retele is not None
            and not self._task_incarcare_initiala_contor_retele.done()
        ):
            return
        self._task_incarcare_initiala_contor_retele = self.hass.async_create_background_task(
            self._async_incarcare_initiala_contor_retele_in_fundal(instantaneu),
            f"utilitati_romania_retele_contor_initial_{self.intrare.entry_id}",
        )

    async def _async_incarcare_initiala_contor_retele_in_fundal(
        self,
        instantaneu: InstantaneuFurnizor,
    ) -> None:
        from .furnizori.retele_electrice import aplica_date_instantanee

        actualizate = 0
        try:
            conturi = [
                cont
                for cont in (getattr(instantaneu, "conturi", None) or [])
                if (getattr(cont, "date_brute", None) or {}).get("suport_date_instantanee") is True
            ]
            for cont in conturi:
                pod = str(getattr(cont, "id_cont", None) or "").strip()
                if not pod:
                    continue
                try:
                    date_instantanee = await self.client.async_incarca_date_contor(pod)
                    rezultat = aplica_date_instantanee(instantaneu, pod, date_instantanee)
                    if rezultat is not None:
                        instantaneu = rezultat
                        actualizate += 1
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug(
                        "Incarcarea initiala a datelor contorului Retele Electrice a esuat pentru POD %s: %s",
                        pod[-4:].rjust(len(pod), "*"),
                        err,
                    )

            if actualizate:
                self.async_set_updated_data(instantaneu)
        finally:
            self._task_incarcare_initiala_contor_retele = None

    def _porneste_actualizare_contor_retele_in_fundal(self) -> None:
        if self.cheie_furnizor != "retele_electrice" or self._interval_date_instantanee_ore <= 0:
            return
        if self._task_actualizare_contor_retele is not None and not self._task_actualizare_contor_retele.done():
            return
        self._task_actualizare_contor_retele = self.hass.async_create_background_task(
            self._async_actualizare_contor_retele_in_fundal(),
            f"utilitati_romania_retele_contor_{self.intrare.entry_id}",
        )

    async def _async_actualizare_contor_retele_in_fundal(self) -> None:
        try:
            while self._interval_date_instantanee_ore > 0:
                await asyncio.sleep(self._interval_date_instantanee_ore * 3600)
                await self.async_actualizeaza_date_instantanee_retele()
        except asyncio.CancelledError:
            raise

    async def async_actualizeaza_date_instantanee_retele(self) -> int:
        if self.cheie_furnizor != "retele_electrice" or self.data is None:
            return 0
        if self._lock_actualizare_contor_retele.locked():
            return 0

        from .furnizori.retele_electrice import aplica_date_instantanee

        actualizate = 0
        async with self._lock_actualizare_contor_retele:
            conturi = [
                cont
                for cont in (getattr(self.data, "conturi", None) or [])
                if (getattr(cont, "date_brute", None) or {}).get("suport_date_instantanee") is True
            ]
            solicitari: list[tuple[str, int]] = []
            for cont in conturi:
                pod = str(getattr(cont, "id_cont", None) or "").strip()
                if not pod:
                    continue
                try:
                    solicitare = await self.client.async_solicita_actualizare_contor(pod)
                    estimare = int(solicitare.get("estimare_secunde") or 180)
                    solicitari.append((pod, max(30, min(estimare, 600))))
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "Solicitarea automata a contorului Retele Electrice a esuat pentru POD %s: %s",
                        pod[-4:].rjust(len(pod), "*"),
                        err,
                    )

            if not solicitari:
                return 0

            await asyncio.sleep(max(estimare for _, estimare in solicitari))

            for pod, _ in solicitari:
                try:
                    date_instantanee = None
                    for incercare in range(4):
                        date_instantanee = await self.client.async_incarca_date_contor(pod)
                        if date_instantanee.get("date_noi_disponibile") is not False:
                            break
                        if incercare < 3:
                            await asyncio.sleep(30)

                    if date_instantanee is None:
                        continue
                    actualizat = aplica_date_instantanee(self.data, pod, date_instantanee)
                    if actualizat is not None:
                        self.data = actualizat
                        actualizate += 1
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "Incarcarea automata a datelor contorului Retele Electrice a esuat pentru POD %s: %s",
                        pod[-4:].rjust(len(pod), "*"),
                        err,
                    )

            if actualizate and self.data is not None:
                self.async_set_updated_data(self.data)
        return actualizate

    def _porneste_refresh_eon_in_fundal(self) -> None:
        if self._task_refresh_eon is not None and not self._task_refresh_eon.done():
            return

        self._task_refresh_eon = self.hass.async_create_background_task(
            self._async_refresh_eon_in_fundal(),
            "utilitati_romania_eon_refresh",
        )

    async def _async_refresh_eon_in_fundal(self) -> None:
        retry_dupa_eroare = 60

        try:
            while True:
                obtine_intarziere = getattr(
                    self.client, "secunde_pana_la_refresh_sesiune", None
                )
                if callable(obtine_intarziere):
                    try:
                        intarziere = float(obtine_intarziere())
                    except (TypeError, ValueError):
                        intarziere = 0.0
                else:
                    intarziere = 0.0

                if intarziere <= 0:
                    intarziere = 30.0

                _LOGGER.debug(
                    "Refresh E.ON programat peste %.0f secunde.", intarziere
                )
                await asyncio.sleep(intarziere)

                try:
                    reimprospatare = getattr(
                        self.client, "async_reimprospateaza_sesiunea_fundal", None
                    )
                    token_data = (
                        await reimprospatare() if callable(reimprospatare) else None
                    )
                    if isinstance(token_data, dict) and token_data:
                        token_curent = self.intrare.data.get(CONF_DATE_TOKEN_EON)
                        if token_curent != token_data:
                            self.hass.config_entries.async_update_entry(
                                self.intrare,
                                data={
                                    **self.intrare.data,
                                    CONF_DATE_TOKEN_EON: token_data,
                                },
                            )
                        _LOGGER.debug(
                            "Tokenul E.ON a fost reinnoit si persistat in config entry."
                        )
                        continue

                    _LOGGER.warning(
                        "Refresh-ul periodic E.ON a esuat. O noua incercare va fi facuta peste %s secunde.",
                        retry_dupa_eroare,
                    )
                    await asyncio.sleep(retry_dupa_eroare)
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "Refresh-ul periodic E.ON a esuat: %s. Retry peste %s secunde.",
                        err,
                        retry_dupa_eroare,
                    )
                    await asyncio.sleep(retry_dupa_eroare)
        except asyncio.CancelledError:
            raise

    def _porneste_refresh_initial_deer_in_fundal(self) -> None:
        if self._task_refresh_initial_deer is not None and not self._task_refresh_initial_deer.done():
            return

        self._task_refresh_initial_deer = self.hass.async_create_task(
            self._async_refresh_initial_deer_in_fundal()
        )

    async def _async_refresh_initial_deer_in_fundal(self) -> None:
        try:
            instantaneu = await self.client.async_obtine_instantaneu_complet()

            try:
                snapshot = self._construieste_snapshot_notificari(instantaneu)
                await self._manager_notificari.proceseaza(snapshot)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Procesarea notificărilor a eșuat pentru %s: %s",
                    self.cheie_furnizor,
                    err,
                )

            self.async_set_updated_data(instantaneu)

        except EroareAutentificare as err:
            _LOGGER.warning(
                "Refresh-ul inițial în fundal a eșuat pentru %s din cauza autentificării: %s",
                self.cheie_furnizor,
                err,
            )
        except EroareConectare as err:
            _LOGGER.warning(
                "Refresh-ul inițial în fundal a eșuat pentru %s din cauza conexiunii: %s",
                self.cheie_furnizor,
                err,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Refresh-ul inițial în fundal a eșuat pentru %s: %s",
                self.cheie_furnizor,
                err,
            )
        finally:
            self._task_refresh_initial_deer = None

    async def _async_update_data(self) -> InstantaneuFurnizor:
        pornire_actualizare = time.monotonic()
        _log_temporar("[UR UPDATE DIAG] start entry=%s furnizor=%s initial=%s", self.intrare.entry_id, self.cheie_furnizor, self.data is None)
        if not self._notificari_incarcate:
            try:
                await self._manager_notificari.async_incarca()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Nu s-a putut încărca storage-ul notificărilor pentru %s: %s",
                    self.cheie_furnizor,
                    err,
                )
            finally:
                self._notificari_incarcate = True

        try:
            etapa = time.monotonic()
            rezultat_licenta = await async_verifica_licenta(self.hass, self.intrare)
            _log_temporar("[UR UPDATE DIAG] licenta entry=%s durata=%.3fs", self.intrare.entry_id, time.monotonic() - etapa)

            # Salvăm rezultatul verificării înainte de validarea strictă, astfel încât
            # senzorii globali de licență să reflecte corect și statusurile negative
            # primite de la server (revoked / expired / invalid). Nu suprascriem însă
            # cache-ul valid cu erori de conectare temporare.
            if rezultat_licenta.valida or not rezultat_licenta.eroare_conectare:
                await async_salveaza_licenta_in_intrare(self.hass, self.intrare, rezultat_licenta)
                await _async_actualizeaza_senzorii_licentei(self.hass)

            valideaza_rezultat_licenta(rezultat_licenta)
        except EroareLicenta as err:
            raise UpdateFailed(f"Licență invalidă: {err}") from err

        try:
            if (
                self.cheie_furnizor == "deer"
                and self.data is None
                and hasattr(self.client, "async_obtine_instantaneu_minim")
                and hasattr(self.client, "async_obtine_instantaneu_complet")
            ):
                instantaneu = await self.client.async_obtine_instantaneu_minim()
                self._porneste_refresh_initial_deer_in_fundal()
                return instantaneu

            etapa = time.monotonic()
            instantaneu = await self.client.async_obtine_instantaneu()
            _log_temporar("[UR UPDATE DIAG] furnizor entry=%s furnizor=%s durata=%.3fs", self.intrare.entry_id, self.cheie_furnizor, time.monotonic() - etapa)

            # Furnizorii cu locuri de consum deja confirmate nu trebuie să
            # înlocuiască starea validă cu o listă goală tranzitorie.
            if self.cheie_furnizor in {"ebloc", "retele_electrice"}:
                conturi_anterioare = getattr(self.data, "conturi", None) or []
                conturi_noi = getattr(instantaneu, "conturi", None) or []
                if conturi_anterioare and not conturi_noi:
                    _LOGGER.warning(
                        "Actualizare respinsă pentru %s: 0 locuri de consum, anterior %s. "
                        "Se păstrează ultima stare validă și se va reîncerca.",
                        self.cheie_furnizor,
                        len(conturi_anterioare),
                    )
                    raise UpdateFailed(
                        f"{self.cheie_furnizor}: lista locurilor de consum a devenit goală "
                        "după o actualizare validă"
                    )

            try:
                snapshot = self._construieste_snapshot_notificari(instantaneu)
                await self._manager_notificari.proceseaza(snapshot)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Procesarea notificărilor a eșuat pentru %s: %s",
                    self.cheie_furnizor,
                    err,
                )

            await self._sincronizeaza_citiri_din_portal(instantaneu)
            self._salveaza_token_runtime_furnizor(instantaneu)

            if self.cheie_furnizor == "retele_electrice" and self.data is None:
                self._porneste_incarcare_initiala_contor_retele_in_fundal(instantaneu)

            _log_temporar("[UR UPDATE DIAG] final entry=%s furnizor=%s durata_totala=%.3fs", self.intrare.entry_id, self.cheie_furnizor, time.monotonic() - pornire_actualizare)
            return instantaneu

        except EroareAutentificare as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except EroareConectare as err:
            raise UpdateFailed(str(err)) from err
        except Exception as err:
            raise UpdateFailed(f"Eroare neașteptată la {self.cheie_furnizor}: {err}") from err



    def _salveaza_token_runtime_furnizor(self, instantaneu: InstantaneuFurnizor) -> None:
        """Persistă datele de sesiune validate în timpul actualizării."""
        if self.cheie_furnizor == "ebloc":
            cookies = self.client.api.exporta_cookie()
            cookie_stocat = self.intrare.data.get(CONF_EBLOC_COOKIES, [])
            # O reautentificare concurentă poate să fi salvat o sesiune nouă.
            # Coordonatorul vechi nu trebuie să o suprascrie înainte de reload.
            if cookie_stocat != self._ebloc_cookie_persistat:
                return
            if cookies != cookie_stocat:
                self.hass.config_entries.async_update_entry(
                    self.intrare, data={**self.intrare.data, CONF_EBLOC_COOKIES: cookies},
                )
                self._ebloc_cookie_persistat = cookies
            return
        if self.cheie_furnizor != "eon":
            return

        extra = getattr(instantaneu, "extra", None)
        if not isinstance(extra, dict):
            return

        token_data = extra.get("token_data")
        if not isinstance(token_data, dict) or not token_data:
            return

        token_curent = self.intrare.data.get(CONF_DATE_TOKEN_EON)
        if token_curent == token_data:
            return

        self.hass.config_entries.async_update_entry(
            self.intrare,
            data={**self.intrare.data, CONF_DATE_TOKEN_EON: token_data},
        )
        _LOGGER.debug("Tokenul E.ON a fost salvat pentru reutilizare după restart.")

    async def _sincronizeaza_citiri_din_portal(self, instantaneu: InstantaneuFurnizor) -> None:
        if getattr(instantaneu, "furnizor", self.cheie_furnizor) != "apa_canal":
            return

        for cont in getattr(instantaneu, "conturi", None) or []:
            id_cont = str(getattr(cont, "id_cont", "") or "").strip()
            raw = getattr(cont, "date_brute", None) or {}
            if not id_cont or not isinstance(raw, dict):
                continue

            ultima = raw.get("last_meter_reading") or {}
            if not isinstance(ultima, dict):
                continue

            valoare = self._float_or_none(ultima.get("value"))
            data_citire = self._normalize_date_like(ultima.get("date")) or ultima.get("date")
            motiv = str(ultima.get("reason") or ultima.get("category") or "").strip().lower()

            if valoare is None or not data_citire:
                continue
            if motiv and not any(token in motiv for token in ("client", "citire client", "customer")):
                continue

            existent = obtine_citire_cache(self.hass, "apa_canal", id_cont) or {}
            existent_valoare = self._float_or_none(existent.get("valoare"))
            existent_timestamp = str(existent.get("timestamp") or "")[:10]
            if existent_valoare == valoare and existent_timestamp == str(data_citire)[:10]:
                continue

            await async_salveaza_citire(
                self.hass,
                "apa_canal",
                id_cont,
                valoare,
                timestamp=str(data_citire),
                sursa="portal",
                extra={
                    "motiv": ultima.get("reason"),
                    "categorie": ultima.get("category"),
                    "serie_contor": ultima.get("serial_number"),
                    "unitate": ultima.get("unit"),
                },
            )

    def _construieste_snapshot_notificari(
        self, instantaneu: InstantaneuFurnizor
    ) -> dict[str, list[dict[str, Any]]]:
        return {
            "facturi": self._extrage_facturi_pentru_notificari(instantaneu),
            "ferestre_index": self._extrage_ferestre_index_pentru_notificari(instantaneu),
        }

    def _extrage_facturi_pentru_notificari(
        self, instantaneu: InstantaneuFurnizor
    ) -> list[dict[str, Any]]:
        facturi_normalizate: list[dict[str, Any]] = []
        facturi = getattr(instantaneu, "facturi", None) or []
        conturi = getattr(instantaneu, "conturi", None) or []
        furnizor = getattr(instantaneu, "furnizor", self.cheie_furnizor)

        conturi_map: dict[str, dict[str, Any]] = {}
        for cont in conturi:
            id_cont = getattr(cont, "id_cont", None)
            if not id_cont:
                continue
            conturi_map[str(id_cont)] = {
                "adresa": getattr(cont, "adresa", None),
                "nume_cont": getattr(cont, "nume", None),
                "tip_utilitate": getattr(cont, "tip_utilitate", None),
                "tip_serviciu": getattr(cont, "tip_serviciu", None),
                "id_contract": getattr(cont, "id_contract", None),
            }

        for factura in facturi:
            factura_id = self._construieste_id_factura(factura, instantaneu)
            if not factura_id:
                continue

            id_cont = getattr(factura, "id_cont", None)
            id_contract = getattr(factura, "id_contract", None)
            info_cont = conturi_map.get(str(id_cont), {}) if id_cont is not None else {}
            id_contract = id_contract or info_cont.get("id_contract")
            adresa = info_cont.get("adresa")
            nume_cont = info_cont.get("nume_cont")

            loc_consum_key = self._cheie_loc_consum_notificare(
                furnizor=furnizor,
                id_cont=id_cont,
                id_contract=id_contract,
                adresa=adresa,
                nume_cont=nume_cont,
                factura_id=factura_id,
                factura=factura,
            )
            if este_loc_consum_ignorat(self.hass, loc_consum_key):
                _LOGGER.debug(
                    "Factura %s pentru %s a fost exclusă din notificări: loc de consum ignorat.",
                    factura_id,
                    furnizor,
                )
                continue

            marcata_manual_platita = self._factura_marcata_manual_platita(
                factura=factura,
                factura_id=factura_id,
                furnizor=furnizor,
                id_cont=id_cont,
            )
            este_platita = marcata_manual_platita or self._factura_este_platita(factura)
            datorie_sigura = (
                False
                if marcata_manual_platita
                else self._factura_are_datorie_sigura(factura)
            )

            facturi_normalizate.append(
                {
                    "id": factura_id,
                    "furnizor": furnizor,
                    "titlu": getattr(factura, "titlu", None),
                    "suma": getattr(factura, "valoare", None),
                    "moneda": getattr(factura, "moneda", None),
                    "scadenta": self._date_to_iso(getattr(factura, "data_scadenta", None)),
                    "data_emitere": self._date_to_iso(getattr(factura, "data_emitere", None)),
                    "platita": este_platita,
                    "datorie_sigura": datorie_sigura,
                    "manual_status_platita": marcata_manual_platita,
                    "stare": getattr(factura, "stare", None),
                    "categorie": getattr(factura, "categorie", None),
                    "id_cont": id_cont,
                    "id_contract": id_contract,
                    "entry_id": self.intrare.entry_id,
                    "loc_consum_key": loc_consum_key,
                    "tip_utilitate": getattr(factura, "tip_utilitate", None) or info_cont.get("tip_utilitate"),
                    "tip_serviciu": getattr(factura, "tip_serviciu", None) or info_cont.get("tip_serviciu"),
                    "este_prosumator": getattr(factura, "este_prosumator", None),
                    "adresa": adresa,
                    "nume_cont": nume_cont,
                    "date_brute": getattr(factura, "date_brute", None),
                }
            )

        return facturi_normalizate

    def _extrage_ferestre_index_pentru_notificari(
        self, instantaneu: InstantaneuFurnizor
    ) -> list[dict[str, Any]]:
        ferestre: list[dict[str, Any]] = []
        furnizor = getattr(instantaneu, "furnizor", self.cheie_furnizor)

        # Notificările pentru transmiterea indexului se generează doar pentru
        # furnizorii pentru care integrarea are efectiv flux de autocitire.
        # DEER, de exemplu, expune date tehnice de contor, dar nu oferă în
        # integrarea noastră un flux real de transmitere index; fără această
        # filtrare poate apărea o notificare falsă.
        furnizori_cu_autocitire = {
            "apa_canal",
            "ebloc",
            "eon",
            "hidroelectrica",
            "myelectrica",
        }
        if furnizor not in furnizori_cu_autocitire:
            return ferestre

        conturi = getattr(instantaneu, "conturi", None) or []

        for cont in conturi:
            loc_consum_key = self._cheie_loc_consum_index(furnizor, cont)
            if este_loc_consum_ignorat(self.hass, loc_consum_key):
                _LOGGER.debug(
                    "Fereastra de index pentru %s / %s a fost exclusă din notificări: loc de consum ignorat.",
                    furnizor,
                    getattr(cont, "id_cont", None),
                )
                continue

            if not self._citire_index_permisa_din_instantaneu(instantaneu, cont):
                continue

            fereastra = self._extrage_fereastra_index_din_cont(cont)
            if not fereastra:
                # Dacă furnizorul confirmă explicit că transmiterea este permisă,
                # dar nu avem o perioadă parsabilă, folosim o fereastră minimă
                # strict pentru notificare. Nu folosim niciodată citiri anterioare
                # drept dovadă că perioada este activă.
                azi = date.today()
                fereastra = (azi.isoformat(), (azi + timedelta(days=5)).isoformat())

            start, end = fereastra
            if not start or not end:
                continue

            ferestre.append(
                {
                    "furnizor": furnizor,
                    "cont": getattr(cont, "id_cont", None),
                    "nume_cont": getattr(cont, "nume", None),
                    "adresa": getattr(cont, "adresa", None),
                    "tip_utilitate": getattr(cont, "tip_utilitate", None),
                    "tip_serviciu": getattr(cont, "tip_serviciu", None),
                    "start": start,
                    "end": end,
                    "citire_permisa": True,
                    "date_brute": getattr(cont, "date_brute", None),
                    "loc_consum_key": loc_consum_key,
                }
            )

        return ferestre

    def _citire_index_permisa_din_instantaneu(
        self,
        instantaneu: InstantaneuFurnizor,
        cont: Any,
    ) -> bool:
        id_cont = str(getattr(cont, "id_cont", "") or "").strip()
        consumuri = getattr(instantaneu, "consumuri", None) or []

        for consum in consumuri:
            if str(getattr(consum, "id_cont", "") or "").strip() != id_cont:
                continue
            if getattr(consum, "cheie", None) not in {"citire_permisa", "citire_index_permisa"}:
                continue

            permis = self._valoare_booleana_stricta(getattr(consum, "valoare", None))
            if permis is not None:
                return permis

        raw = getattr(cont, "date_brute", None) or {}
        if not isinstance(raw, dict):
            return False

        permis = self._citire_index_permisa_din_raw(raw)
        return permis is True

    def _citire_index_permisa_din_raw(self, raw: dict[str, Any]) -> bool | None:
        chei_directe = (
            "citire_permisa",
            "citire_index_permisa",
            "reading_allowed",
            "readingAvailable",
            "reading_available",
            "self_reading_allowed",
            "can_submit_index",
            "canSubmitIndex",
            "index_submission_allowed",
            "autocitire_permisa",
            "PACIndicator",
        )

        for cheie in chei_directe:
            if cheie not in raw:
                continue
            permis = self._valoare_booleana_stricta(raw.get(cheie))
            if permis is not None:
                return permis

        window_data = raw.get("window_data") or raw.get("meter_reading_window") or {}
        if isinstance(window_data, dict):
            for cheie in (
                "Is_Window_Open",
                "is_window_open",
                "IsWindowOpen",
                "window_open",
                "open",
                "active",
                "citire_permisa",
                "reading_allowed",
            ):
                if cheie not in window_data:
                    continue
                permis = self._valoare_booleana_stricta(window_data.get(cheie))
                if permis is not None:
                    return permis

        meter_list = raw.get("meter_list") or {}
        if isinstance(meter_list, dict):
            for cheie in ("PACIndicator", "citire_permisa", "reading_allowed"):
                if cheie not in meter_list:
                    continue
                permis = self._valoare_booleana_stricta(meter_list.get(cheie))
                if permis is not None:
                    return permis

        return None

    @staticmethod
    def _valoare_booleana_stricta(valoare: Any) -> bool | None:
        if valoare is None:
            return None

        if isinstance(valoare, bool):
            return valoare

        if isinstance(valoare, (int, float)):
            if int(valoare) == 1:
                return True
            if int(valoare) == 0:
                return False
            return None

        text = str(valoare).strip().lower()
        if not text:
            return None

        valori_true = {
            "da",
            "true",
            "1",
            "yes",
            "on",
            "open",
            "opened",
            "deschis",
            "activ",
            "activa",
            "activă",
            "permisa",
            "permisă",
            "permis",
            "allowed",
            "available",
            "x",
            "y",
        }
        valori_false = {
            "nu",
            "false",
            "0",
            "no",
            "off",
            "closed",
            "inchis",
            "închis",
            "inactiv",
            "inactiva",
            "inactivă",
            "nepermis",
            "nepermisa",
            "nepermisă",
            "not_allowed",
            "unavailable",
            "indisponibil",
            "unknown",
            "necunoscut",
        }

        if text in valori_true:
            return True
        if text in valori_false:
            return False

        return None

    def _extrage_fereastra_index_din_cont(
        self, cont: Any
    ) -> tuple[str | None, str | None] | None:
        raw = getattr(cont, "date_brute", None) or {}
        if not isinstance(raw, dict):
            return None

        start = self._normalize_date_like(
            raw.get("fereastra_citire_start")
            or raw.get("reading_period_start")
            or raw.get("readingStartDate")
            or raw.get("start_date")
        )
        end = self._normalize_date_like(
            raw.get("fereastra_citire_end")
            or raw.get("reading_period_end")
            or raw.get("readingEndDate")
            or raw.get("end_date")
        )
        if start and end:
            return start, end

        window_data = raw.get("window_data") or raw.get("meter_reading_window") or {}
        if isinstance(window_data, dict):
            start = self._normalize_date_like(
                window_data.get("StartDate")
                or window_data.get("StartDateENC")
                or window_data.get("start_date")
                or window_data.get("startDate")
            )
            end = self._normalize_date_like(
                window_data.get("EndDate")
                or window_data.get("EndDateENC")
                or window_data.get("end_date")
                or window_data.get("endDate")
            )
            if start and end:
                return start, end

        start = self._normalize_date_like(
            raw.get("StartDatePAC")
            or raw.get("inceput_perioada")
            or raw.get("indecsi_start")
        )
        end = self._normalize_date_like(
            raw.get("EndDatePAC")
            or raw.get("sfarsit_perioada")
            or raw.get("indecsi_end")
        )
        if start and end:
            return start, end

        contoare = raw.get("contoare") or []
        if isinstance(contoare, list):
            for contor in contoare:
                if not isinstance(contor, dict):
                    continue

                start = self._normalize_date_like(
                    contor.get("indecsi_start")
                    or contor.get("inceput_perioada")
                    or contor.get("start")
                )
                end = self._normalize_date_like(
                    contor.get("indecsi_end")
                    or contor.get("sfarsit_perioada")
                    or contor.get("end")
                )
                if start and end:
                    return start, end

        return None

    def _cheie_loc_consum_notificare(
        self,
        *,
        furnizor: Any,
        id_cont: Any,
        id_contract: Any,
        adresa: Any,
        nume_cont: Any,
        factura_id: Any,
        factura: Any,
    ) -> str | None:
        furnizor_text = str(furnizor or "").strip()
        furnizor_key = normalize_text(furnizor_text).lower()
        entry_id = self.intrare.entry_id

        if furnizor_key == "nova":
            locatie = str(adresa or nume_cont or "").strip()
            raw = getattr(factura, "date_brute", None) or {}
            identificator = None
            if isinstance(raw, dict):
                identificator = (
                    raw.get("meteringPointId")
                    or raw.get("meteringPointCode")
                    or raw.get("consumptionPointId")
                    or raw.get("placeId")
                    or raw.get("contractId")
                )
            identificator = identificator or id_contract or id_cont or factura_id
            locatie_text = normalize_text(locatie).lower()
            identificator_text = normalize_text(str(identificator or "")).lower()
            if entry_id and furnizor_key and (locatie_text or identificator_text):
                return f"{entry_id}:{furnizor_key}:locatie_factura:{locatie_text}:{identificator_text}"

        return construieste_cheie_loc_consum(
            entry_id,
            furnizor_text,
            id_cont=str(id_cont or "") or None,
            id_contract=str(id_contract or "") or None,
            locatie_cheie=str(adresa or nume_cont or "") or None,
            eticheta=str(nume_cont or adresa or "") or None,
        )

    def _cheie_loc_consum_index(self, furnizor: Any, cont: Any) -> str | None:
        return construieste_cheie_loc_consum(
            self.intrare.entry_id,
            str(furnizor or ""),
            id_cont=str(getattr(cont, "id_cont", None) or "") or None,
            id_contract=str(getattr(cont, "id_contract", None) or "") or None,
            locatie_cheie=str(getattr(cont, "adresa", None) or getattr(cont, "nume", None) or "") or None,
            eticheta=str(getattr(cont, "nume", None) or getattr(cont, "adresa", None) or "") or None,
        )

    def _factura_marcata_manual_platita(
        self,
        *,
        factura: Any,
        factura_id: str,
        furnizor: Any,
        id_cont: Any,
    ) -> bool:
        domain_data = self.hass.data.get(DOMENIU, {}) if hasattr(self.hass, "data") else {}
        cache = domain_data.get("_status_facturi_manual")
        if not isinstance(cache, dict) or not cache:
            return False

        cheie = construieste_cheie_status_factura(
            self.intrare.entry_id,
            str(furnizor or ""),
            str(id_cont or "") or None,
            factura_id,
            getattr(factura, "titlu", None),
            self._date_to_iso(getattr(factura, "data_emitere", None)),
            getattr(factura, "valoare", None),
            getattr(factura, "moneda", None),
        )
        if not cheie:
            return False

        value = cache.get(cheie)
        return bool(isinstance(value, dict) and str(value.get("status") or "").lower() == "paid")

    def _factura_este_platita(self, factura: Any) -> bool:
        stare = str(getattr(factura, "stare", None) or "").strip().lower()
        raw = getattr(factura, "date_brute", None) or {}

        if isinstance(raw, list):
            raw = {"items": raw}
        if not isinstance(raw, dict):
            raw = {}

        if stare in {
            "platita",
            "plătită",
            "platit",
            "plătit",
            "achitat",
            "achitata",
            "paid",
            "closed",
            "settled",
            "stins",
            "stinsa",
        }:
            return True

        restante_candidates = self._valori_restante_factura(raw)
        for valoare in restante_candidates:
            numar = self._float_or_none(valoare)
            if numar is None:
                continue
            if numar > 0:
                return False
            if numar == 0:
                return True

        status_text = self._status_text_factura(raw)
        if status_text in {
            "paid",
            "platita",
            "plătită",
            "achitat",
            "achitata",
            "settled",
            "closed",
            "stins",
            "stinsa",
        }:
            return True

        return False

    def _factura_are_datorie_sigura(self, factura: Any) -> bool:
        stare = str(getattr(factura, "stare", None) or "").strip().lower()
        raw = getattr(factura, "date_brute", None) or {}

        if isinstance(raw, list):
            raw = {"items": raw}
        if not isinstance(raw, dict):
            raw = {}

        if stare in {
            "neplatita",
            "neplătită",
            "neachitat",
            "neachitata",
            "unpaid",
            "remaining",
            "restant",
            "restanta",
            "open",
            "due",
            "de plata",
            "de_plata",
            "scadent",
            "scadenta",
            "overdue",
        }:
            return True

        if stare in {
            "platita",
            "plătită",
            "platit",
            "plătit",
            "achitat",
            "achitata",
            "paid",
            "closed",
            "settled",
            "stins",
            "stinsa",
        }:
            return False

        for valoare in self._valori_restante_factura(raw):
            numar = self._float_or_none(valoare)
            if numar is None:
                continue
            return numar > 0

        status_text = self._status_text_factura(raw)
        if status_text in {
            "unpaid",
            "neplatita",
            "neplătită",
            "neachitat",
            "neachitata",
            "restant",
            "restanta",
            "remaining",
            "open",
            "due",
            "de plata",
            "de_plata",
            "scadent",
            "scadenta",
            "overdue",
        }:
            return True

        return False

    @staticmethod
    def _valori_restante_factura(raw: dict[str, Any]) -> list[Any]:
        return [
            raw.get("rest_plata"),
            raw.get("sold"),
            raw.get("sold_curent"),
            raw.get("amount_remaining"),
            raw.get("AmountRemaining"),
            raw.get("remainingAmount"),
            raw.get("remaining"),
            raw.get("remainingValue"),
            raw.get("rest"),
            raw.get("restToPay"),
            raw.get("amountToPay"),
            raw.get("UnpaidValue"),
            raw.get("AmountDue"),
            raw.get("balance"),
            raw.get("Balance"),
        ]

    @staticmethod
    def _status_text_factura(raw: dict[str, Any]) -> str:
        return str(
            raw.get("invoice_status")
            or raw.get("InvoiceStatus")
            or raw.get("payment_status")
            or raw.get("PaymentStatus")
            or raw.get("status")
            or raw.get("Status")
            or raw.get("stare")
            or ""
        ).strip().lower()

    def _construieste_id_factura(self, factura: Any, instantaneu: InstantaneuFurnizor) -> str | None:
        id_factura = getattr(factura, "id_factura", None)
        if id_factura:
            return str(id_factura)

        parti = [
            getattr(instantaneu, "furnizor", self.cheie_furnizor),
            getattr(factura, "id_cont", None),
            getattr(factura, "id_contract", None),
            getattr(factura, "titlu", None),
            self._date_to_iso(getattr(factura, "data_emitere", None)),
            self._date_to_iso(getattr(factura, "data_scadenta", None)),
            str(getattr(factura, "valoare", None))
            if getattr(factura, "valoare", None) is not None
            else None,
        ]
        valori = [str(x).strip() for x in parti if x not in (None, "", "None")]
        return "|".join(valori) if valori else None

    @staticmethod
    def _float_or_none(valoare: Any) -> float | None:
        if valoare in (None, "", "None"):
            return None
        try:
            text = str(valoare).strip().replace(" ", "")
            text = text.replace(".", "").replace(",", ".") if "," in text and "." in text else text.replace(",", ".")
            return float(text)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _date_to_iso(valoare: date | datetime | str | None) -> str | None:
        if valoare is None:
            return None
        if isinstance(valoare, datetime):
            return valoare.date().isoformat()
        if isinstance(valoare, date):
            return valoare.isoformat()
        if isinstance(valoare, str):
            return CoordonatorUtilitatiRomania._normalize_date_like(valoare)
        return None

    @staticmethod
    def _normalize_date_like(valoare: Any) -> str | None:
        if valoare in (None, ""):
            return None

        if isinstance(valoare, datetime):
            return valoare.date().isoformat()

        if isinstance(valoare, date):
            return valoare.isoformat()

        text = str(valoare).strip()
        if not text:
            return None

        text = text.replace("Z", "+00:00")

        try:
            return datetime.fromisoformat(text).date().isoformat()
        except ValueError:
            pass

        for fmt in ("%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt).date().isoformat()
            except ValueError:
                continue

        if "T" in text:
            baza = text.split("T", 1)[0]
            try:
                return datetime.strptime(baza, "%Y-%m-%d").date().isoformat()
            except ValueError:
                pass

        return None
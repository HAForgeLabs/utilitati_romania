"""Coordonator și bază de entități pentru tarifele YellowGrid."""
from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from .const import DOMENIU
from .exceptions import EroareLicenta
from .furnizori.yellowgrid_preturi import tarif_curent, zi_locala
from .licentiere import async_verifica_licenta, valideaza_rezultat_licenta
from .naming import build_provider_slug

_LOGGER = logging.getLogger(__name__)


class CoordonatorPreturiYellowGrid(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(self, parinte) -> None:
        self.parinte = parinte
        self.intrare = parinte.intrare
        super().__init__(parinte.hass, _LOGGER,
                         name=f"{DOMENIU}_yellowgrid_preturi",
                         update_interval=timedelta(minutes=30), config_entry=self.intrare)

    async def _async_update_data(self) -> dict[str, Any]:
        instantaneu = self.parinte.data
        if instantaneu is None:
            return {}
        # Aceeași verificare de licență ca pentru datele principale; prețurile nu
        # sunt o cale alternativă de acces dacă licența nu mai este valabilă.
        try:
            valideaza_rezultat_licenta(await async_verifica_licenta(self.hass, self.intrare))
        except EroareLicenta as err:
            raise UpdateFailed("Licență indisponibilă pentru tarifele YellowGrid") from err
        identificatori = [cont.id_cont for cont in instantaneu.conturi if cont.id_cont]
        return await self.parinte.client.async_obtine_preturi(identificatori)


def info_device_yellowgrid(entry_id: str, cont) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMENIU, f"{entry_id}_yellowgrid_{cont.id_cont}")},
        name=f"YellowGrid - {cont.nume}", manufacturer="YellowGrid", model="Instalație fotovoltaică",
    )


class EntitatePreturiYellowGrid(CoordinatorEntity[CoordonatorPreturiYellowGrid]):
    _attr_has_entity_name = True

    def __init__(self, coordonator: CoordonatorPreturiYellowGrid, cont, cheie: str) -> None:
        super().__init__(coordonator)
        self._id_instalatie = cont.id_cont
        self._attr_unique_id = f"{coordonator.intrare.entry_id}_yellowgrid_{cont.id_cont}_{cheie}"
        self._attr_suggested_object_id = f"{build_provider_slug('yellowgrid', cont.nume, cont.id_cont)}_{cheie}"
        self._attr_device_info = info_device_yellowgrid(coordonator.intrare.entry_id, cont)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_track_utc_time_change(
            self.hass, self._actualizeaza_interval, minute=[0, 15, 30, 45], second=0,
        ))

    @callback
    def _actualizeaza_interval(self, _acum) -> None:
        self.async_write_ha_state()

    def _plan(self, decalaj: int = 0) -> dict[str, Any] | None:
        if not self.coordinator.last_update_success:
            return None
        data = (zi_locala() + timedelta(days=decalaj)).isoformat()
        instalatie = (self.coordinator.data or {}).get(self._id_instalatie) or {}
        return instalatie.get(data)

    def _tarif_curent(self):
        return tarif_curent(self._plan())

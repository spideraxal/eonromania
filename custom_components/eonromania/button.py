"""Butoanele de trimitere a indexului."""

from __future__ import annotations

import logging
from collections.abc import Callable

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import EonConfigEntry
from .api import EonError
from .const import DOMAIN
from .coordinator import EonRomaniaCoordinator
from .helpers import (
    UTILITY_BUTTON_CONFIG,
    detect_utility_type_individual,
    find_register,
    get_meter_data,
)

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1


def _build_buttons(coordinator: EonRomaniaCoordinator) -> list[TrimiteIndexButton]:
    """Un buton per contract individual sau per subcontract DUO."""
    data = coordinator.data
    if not data or coordinator.account_only:
        return []
    if not coordinator.is_collective:
        utility = detect_utility_type_individual(data)
        return [TrimiteIndexButton(coordinator, coordinator.cod_incasare, utility)]
    return [
        TrimiteIndexButton(coordinator, s["accountContract"], s["utilityType"], True)
        for s in data.get("subcontracts") or []
        if s.get("accountContract") and s.get("utilityType") in UTILITY_BUTTON_CONFIG
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EonConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Adaugă butoanele, inclusiv pentru contractele citite abia mai târziu."""

    def watch(coordinator: EonRomaniaCoordinator) -> Callable[[], None]:
        added: set[str | None] = set()

        @callback
        def add_new() -> None:
            new = [b for b in _build_buttons(coordinator) if b.unique_id not in added]
            added.update(b.unique_id for b in new)
            if new:
                async_add_entities(new)

        add_new()
        return coordinator.async_add_listener(add_new)

    for coordinator in entry.runtime_data.coordinators.values():
        entry.async_on_unload(watch(coordinator))


class TrimiteIndexButton(CoordinatorEntity[EonRomaniaCoordinator], ButtonEntity):
    """Trimite la E·ON indexul scris în input_number."""

    _attr_has_entity_name = False

    def __init__(
        self,
        coordinator: EonRomaniaCoordinator,
        account_contract: str,
        utility_type: str,
        is_subcontract: bool = False,
    ) -> None:
        """Inițializează butonul."""
        super().__init__(coordinator)
        self._account_contract = account_contract
        self._is_subcontract = is_subcontract
        config = UTILITY_BUTTON_CONFIG[utility_type]
        self._input_number = config["input_number"]
        self._attr_name = config["label"]
        self._attr_icon = config["icon"]
        self._attr_unique_id = f"{DOMAIN}_trimite_index_{account_contract}"
        self.entity_id = f"button.{DOMAIN}_{account_contract}_{config['suffix']}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.cod_incasare)},
            name=f"E·ON România ({coordinator.cod_incasare})",
            manufacturer="E·ON România",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_press(self) -> None:
        """Trimite indexul; orice eșec apare ca eroare în interfață."""
        state = self.hass.states.get(self._input_number)
        if state is None:
            raise HomeAssistantError(f"Nu există entitatea {self._input_number}.")
        try:
            value = int(float(state.state))
        except ValueError as err:
            raise HomeAssistantError(
                f"Valoare invalidă în {self._input_number}: „{state.state}”."
            ) from err

        meter_data = get_meter_data(
            self.coordinator.data, self._account_contract, is_subcontract=self._is_subcontract
        )
        register = find_register(meter_data)
        if register is None:
            raise HomeAssistantError(
                "E·ON nu a trimis datele contorului. Verificați dacă perioada de citire e deschisă."
            )
        # Un index mai mic decât cel validat e aproape sigur o greșeală (de exemplu
        # input_number rămas la 0), iar o citire greșită ajunge pe factură
        last = register.get("oldValue")
        if last is not None and value < float(last):
            raise HomeAssistantError(
                f"Indexul {value} este mai mic decât ultimul index validat ({last}). Nu a fost trimis."
            )

        try:
            await self.coordinator.api_client.async_submit_meter_index(
                self._account_contract, [{"ablbelnr": register["ablbelnr"], "indexValue": value}]
            )
        except EonError as err:
            raise HomeAssistantError(f"Indexul {value} nu a fost trimis: {err}") from err
        _LOGGER.info("Indexul a fost trimis la E·ON")
        await self.coordinator.async_request_refresh()

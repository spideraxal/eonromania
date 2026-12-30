"""Integrarea E·ON România."""

import logging
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntry

from .api import EonApiClient, EonApiError, EonAuthError
from .const import DEFAULT_UPDATE_INTERVAL, DOMAIN, PLATFORMS
from .coordinator import EonRomaniaCoordinator
from .helpers import build_contract_metadata

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

ACCOUNT_KEY = "__account__"


@dataclass
class EonRomaniaRuntimeData:
    """Datele folosite cât timp intrarea e încărcată."""

    coordinators: dict[str, EonRomaniaCoordinator]


type EonConfigEntry = ConfigEntry[EonRomaniaRuntimeData]


async def async_setup_entry(hass: HomeAssistant, entry: EonConfigEntry) -> bool:
    """Configurează un cont E·ON."""
    api = EonApiClient(
        async_get_clientsession(hass), entry.data["username"], entry.data["password"]
    )
    if token := entry.data.get("token_data"):
        api.inject_token(token)
    try:
        await api.async_ensure_authenticated()
    except EonAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except EonApiError as err:
        raise ConfigEntryNotReady(str(err)) from err

    contracts: list[str] = entry.data.get("selected_contracts") or []
    metadata = await _async_contract_metadata(hass, entry, api, contracts)
    interval = entry.data.get("update_interval", DEFAULT_UPDATE_INTERVAL)

    if contracts:
        coordinators = {
            cod: EonRomaniaCoordinator(
                hass,
                entry,
                api,
                cod,
                interval,
                is_collective=metadata.get(cod, {}).get("is_collective", False),
                utility_type=metadata.get(cod, {}).get("utility_type", ""),
            )
            for cod in contracts
        }
    else:
        coordinators = {
            ACCOUNT_KEY: EonRomaniaCoordinator(
                hass, entry, api, ACCOUNT_KEY, interval, account_only=True
            )
        }

    # Un contract cu probleme nu le oprește pe celelalte: își reia singur încercările
    for coordinator in coordinators.values():
        await coordinator.async_refresh()
        if isinstance(coordinator.last_exception, ConfigEntryAuthFailed):
            raise coordinator.last_exception
    if not any(c.last_update_success for c in coordinators.values()):
        error = next(iter(coordinators.values())).last_exception
        raise ConfigEntryNotReady(str(error)) from error

    entry.runtime_data = EonRomaniaRuntimeData(coordinators)
    _remove_license_entities(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_contract_metadata(
    hass: HomeAssistant, entry: EonConfigEntry, api: EonApiClient, contracts: list[str]
) -> dict[str, dict]:
    """Tipul fiecărui contract; intrările vechi nu îl au salvat, deci îl cerem o dată."""
    metadata: dict[str, dict] = entry.data.get("contract_metadata") or {}
    if all(cod in metadata for cod in contracts):
        return metadata
    try:
        found = build_contract_metadata(await api.async_fetch_contracts_list())
    except EonAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except EonApiError as err:
        _LOGGER.debug("Tipul contractelor nu a putut fi citit: %s", err)
        return metadata
    unknown = {cod: {"utility_type": "", "is_collective": False} for cod in contracts}
    metadata = {**unknown, **found, **metadata}
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "contract_metadata": metadata}
    )
    return metadata


def _remove_license_entities(hass: HomeAssistant, entry: EonConfigEntry) -> None:
    """Șterge senzorul „Licență necesară” rămas de la versiunile vechi."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.unique_id.startswith(f"{DOMAIN}_licenta_"):
            registry.async_remove(entity.entity_id)


async def async_unload_entry(hass: HomeAssistant, entry: EonConfigEntry) -> bool:
    """Descarcă intrarea."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: EonConfigEntry, device: DeviceEntry
) -> bool:
    """Permite ștergerea din interfață a contractelor care nu mai sunt monitorizate."""
    active = {(DOMAIN, cod) for cod in entry.data.get("selected_contracts") or []}
    return not active & device.identifiers


async def async_migrate_entry(hass: HomeAssistant, entry: EonConfigEntry) -> bool:
    """Migrare de la versiuni vechi."""
    if entry.version > 3:
        _LOGGER.error(
            "Intrarea E·ON a fost creată de o versiune mai nouă a altei variante a "
            "integrării. Ștergeți-o și adăugați contul din nou."
        )
        return False
    if entry.version < 3:
        # v1/v2 aveau un singur contract (cod_incasare)
        cod = entry.data.get("cod_incasare")
        data = {
            "username": entry.data.get("username", ""),
            "password": entry.data.get("password", ""),
            "update_interval": entry.data.get(
                "update_interval", entry.options.get("update_interval", DEFAULT_UPDATE_INTERVAL)
            ),
            "select_all": False,
            "selected_contracts": [cod] if cod else [],
        }
        if token := entry.data.get("token_data"):
            data["token_data"] = token
        hass.config_entries.async_update_entry(entry, data=data, options={}, version=3)
    return True

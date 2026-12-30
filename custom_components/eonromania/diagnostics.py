"""Date de diagnostic, fără informații personale (se atașează la issue-uri publice)."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import EonConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: EonConfigEntry
) -> dict[str, Any]:
    """Starea integrării; contractele sunt numerotate, nu numite."""
    runtime = getattr(entry, "runtime_data", None)
    contracts = {}
    for index, coordinator in enumerate(runtime.coordinators.values() if runtime else [], 1):
        data = coordinator.data or {}
        contracts[f"contract_{index}"] = {
            "is_collective": coordinator.is_collective,
            "account_only": coordinator.account_only,
            "last_update_success": coordinator.last_update_success,
            "unit": data.get("um"),
            "has_prosum": coordinator.has_prosum,
            "has_rescheduling": coordinator.has_rescheduling,
            "received": sorted(k for k, v in data.items() if v),
            "failed": sorted({key.split(":")[0] for key in coordinator.failed}),
        }
    token = entry.data.get("token_data") or {}
    return {
        "version": entry.version,
        "update_interval": entry.data.get("update_interval"),
        "auth_flow": token.get("auth_flow"),
        "requires_mfa": token.get("requires_mfa"),
        "contracts": contracts,
    }

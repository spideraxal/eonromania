"""DataUpdateCoordinator pentru integrarea E·ON România.

- La fiecare actualizare: contract, sold, facturi neachitate, index, convenție.
- La fiecare a 4-a (o dată pe zi, la 6 ore): și plăți, prosumator, eșalonări, istoric.
- Dacă o cerere eșuează se păstrează ultima valoare bună, iar cererea se repetă
  la următoarea actualizare. Ce nu s-a putut citi niciodată apare ca necunoscut.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from functools import partial
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import EonApiClient, EonApiError, EonAuthError
from .const import DOMAIN, RETRY_INTERVAL

_LOGGER = logging.getLogger(__name__)

HEAVY_REFRESH_EVERY = 4
# Destule pagini pentru doi ani de plăți
MAX_PAGINATED_PAGES = 10

type Calls = dict[str, Callable[[], Awaitable[Any]]]


class EonRomaniaCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Datele unui contract E·ON (sau ale unui cont fără contracte)."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api_client: EonApiClient,
        cod_incasare: str,
        update_interval: int,
        is_collective: bool = False,
        utility_type: str = "",
        account_only: bool = False,
    ) -> None:
        """Inițializează coordinatorul."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} (…{cod_incasare[-4:]})",
            update_interval=timedelta(seconds=update_interval),
        )
        self.api_client = api_client
        self.cod_incasare = cod_incasare
        self.is_collective = is_collective
        self.account_only = account_only
        self._utility_type = utility_type
        self._refresh_counter = 0
        # Ultimul răspuns bun al fiecărei cereri
        self._cache: dict[str, Any] = {}
        # Cererile al căror ultim răspuns a fost o eroare
        self.failed: set[str] = set()

    @property
    def has_prosum(self) -> bool:
        """Contractul are facturi sau sold de prosumator."""
        if self._cache.get("invoices_prosum"):
            return True
        balance = self._cache.get("invoice_balance_prosum")
        return isinstance(balance, dict) and bool(
            balance.get("totalBalance") or balance.get("balance")
        )

    @property
    def has_rescheduling(self) -> bool:
        """Contractul are planuri de eșalonare."""
        return bool(self._cache.get("rescheduling_plans"))

    def known(self, key: str) -> bool:
        """True dacă cererea a reușit cel puțin o dată (un răspuns gol e tot un răspuns)."""
        return key in self._cache

    async def _async_update_data(self) -> dict[str, Any]:
        """Actualizează datele contractului."""
        try:
            try:
                await self.api_client.async_ensure_authenticated()
                if self.account_only:
                    data = await self._async_update_account()
                else:
                    data = await self._async_update_contract()
            finally:
                # Chiar dacă restul eșuează: E·ON poate schimba token-ul de reînnoire,
                # iar pierderea celui nou ar cere un alt cod 2FA
                self._persist_token()
        except EonAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except EonApiError as err:
            raise UpdateFailed(str(err), retry_after=RETRY_INTERVAL) from err
        self._refresh_counter += 1
        return data

    async def _async_update_account(self) -> dict[str, Any]:
        user_details = await self.api_client.async_fetch_user_details()
        if not isinstance(user_details, dict) or not user_details:
            raise EonApiError("E·ON nu a trimis datele personale")
        return {"account_only": True, "user_details": user_details}

    async def _async_update_contract(self) -> dict[str, Any]:
        api = self.api_client
        cod = self.cod_incasare

        calls: Calls = {
            "contract_details": partial(api.async_fetch_contract_details, cod),
            "invoice_balance": partial(api.async_fetch_invoice_balance, cod),
            "invoices_unpaid": partial(api.async_fetch_invoices_unpaid, cod),
        }
        daily: Calls = {
            "payments": partial(api.async_fetch_payments, cod, MAX_PAGINATED_PAGES),
            "invoices_prosum": partial(api.async_fetch_invoices_prosum, cod, MAX_PAGINATED_PAGES),
            "invoice_balance_prosum": partial(api.async_fetch_invoice_balance_prosum, cod),
            "rescheduling_plans": partial(api.async_fetch_rescheduling_plans, cod),
        }
        if self.is_collective:
            calls["subcontracts"] = partial(
                api.async_fetch_contracts_list, collective_contract=cod
            )
        else:
            calls["meter_index"] = partial(api.async_fetch_meter_index, cod)
            calls["consumption_convention"] = partial(api.async_fetch_consumption_convention, cod)
            daily["graphic_consumption"] = partial(api.async_fetch_graphic_consumption, cod)
            daily["meter_history"] = partial(api.async_fetch_meter_history, cod)

        heavy = self._refresh_counter % HEAVY_REFRESH_EVERY == 0
        calls |= {k: call for k, call in daily.items() if heavy or k in self.failed}
        await self._async_fetch(calls)

        essential = {"contract_details"} if self.is_collective else {"contract_details", "meter_index"}
        if essential <= self.failed:
            raise EonApiError("E·ON nu a trimis datele contractului")

        cache = self._cache
        data: dict[str, Any] = {
            key: cache.get(key)
            for key in (
                "contract_details",
                "invoices_unpaid",
                "invoices_prosum",
                "invoice_balance",
                "invoice_balance_prosum",
                "rescheduling_plans",
                "graphic_consumption",
                "meter_index",
                "consumption_convention",
                "meter_history",
                "payments",
                "subcontracts",
            )
        }
        data["is_collective"] = self.is_collective
        data["um"] = self._detect_unit()
        if self.is_collective:
            data |= await self._async_update_subcontracts()
        return data

    async def _async_update_subcontracts(self) -> dict[str, Any]:
        """Detaliile, convenția și indexul fiecărui subcontract DUO."""
        api = self.api_client
        codes = [
            s["accountContract"]
            for s in self._cache.get("subcontracts") or []
            if s.get("accountContract")
        ]
        calls: Calls = {}
        for code in codes:
            calls[f"details:{code}"] = partial(api.async_fetch_contract_details, code)
            calls[f"convention:{code}"] = partial(api.async_fetch_consumption_convention, code)
            calls[f"meter_index:{code}"] = partial(api.async_fetch_meter_index, code)
        await self._async_fetch(calls)

        def collect(kind: str, expected: type) -> dict[str, Any]:
            values = {code: self._cache.get(f"{kind}:{code}") for code in codes}
            return {c: v for c, v in values.items() if v and isinstance(v, expected)}

        return {
            "subcontracts_details": list(collect("details", dict).values()),
            "subcontracts_conventions": collect("convention", list),
            "subcontracts_meter_index": collect("meter_index", dict),
        }

    async def _async_fetch(self, calls: Calls) -> None:
        """Rulează cererile în paralel și păstrează răspunsurile bune."""
        results = await asyncio.gather(*(call() for call in calls.values()), return_exceptions=True)
        for key, result in zip(calls, results, strict=True):
            if isinstance(result, EonApiError):
                # O singură avertizare per problemă, nu una la fiecare actualizare
                level = logging.DEBUG if key in self.failed else logging.WARNING
                _LOGGER.log(level, "Date E·ON indisponibile: %s", result)
                self.failed.add(key)
            elif isinstance(result, BaseException):
                raise result
            else:
                self._cache[key] = result
                self.failed.discard(key)

    def _detect_unit(self) -> str:
        """Unitatea contractului: "m3" (gaz) sau "kwh" (electricitate)."""
        graphic = self._cache.get("graphic_consumption")
        if isinstance(graphic, dict) and graphic.get("um"):
            return str(graphic["um"]).lower()
        details = self._cache.get("contract_details")
        details = details if isinstance(details, dict) else {}
        utility = self._utility_type or details.get("utilityType")
        if utility == "01" or details.get("portfolioName") == "EE":
            return "kwh"
        return "m3"

    def _persist_token(self) -> None:
        """Salvează sesiunea, ca o repornire să nu ceară alt cod 2FA."""
        token = self.api_client.export_token_data()
        if token is None:
            return
        old = self.config_entry.data.get("token_data") or {}
        if all(old.get(k) == token[k] for k in ("access_token", "refresh_token")):
            return
        self.hass.config_entries.async_update_entry(
            self.config_entry, data={**self.config_entry.data, "token_data": token}
        )

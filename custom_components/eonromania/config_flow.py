"""Configurarea integrării E·ON România: cont, cod 2FA (dacă e cerut), contracte."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import EonApiClient, EonApiError, EonAuthError, EonError
from .const import DEFAULT_UPDATE_INTERVAL, DOMAIN, MIN_UPDATE_INTERVAL
from .helpers import (
    build_contract_metadata,
    build_contract_options,
    mask_email,
    resolve_selection,
)

_LOGGER = logging.getLogger(__name__)

EMAIL = TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username"))
PASSWORD = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)


def _account_schema(username: str = "", interval: int = DEFAULT_UPDATE_INTERVAL) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required("username", default=username or vol.UNDEFINED): EMAIL,
            vol.Required("password"): PASSWORD,
            vol.Required("update_interval", default=max(interval, MIN_UPDATE_INTERVAL)): vol.All(
                int, vol.Range(min=MIN_UPDATE_INTERVAL)
            ),
        }
    )


def _select(options: list[SelectOptionDict], multiple: bool) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(options=options, multiple=multiple, mode=SelectSelectorMode.LIST)
    )


class _EonLoginFlow:
    """Pașii comuni: login, cod 2FA, selecția contractelor."""

    _api: EonApiClient | None = None
    _username: str = ""
    _password: str = ""
    _update_interval: int = DEFAULT_UPDATE_INTERVAL
    _contracts: list[dict]
    _mfa_type: str = ""
    _mfa_alternative: str = ""

    # ── De implementat de fiecare flux ──

    async def _async_finish(self, account: dict[str, Any]) -> ConfigFlowResult:
        """Salvează contul și contractele alese."""
        raise NotImplementedError

    def _current_selection(self) -> tuple[bool, list[str]]:
        """Selecția salvată: (toate, coduri)."""
        return False, []

    async def _async_after_login(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Avem sesiune: citim contractele. None = eroare, afișată în formular."""
        try:
            self._contracts = await self._api.async_fetch_contracts_list()
        except EonError as err:
            _LOGGER.warning("Contractele E·ON nu au putut fi citite: %s", err)
            errors["base"] = "cannot_connect"
            return None
        if build_contract_options(self._contracts):
            return await self.async_step_select_contracts()
        # Cont valid, fără contracte: rămâne doar senzorul cu datele personale
        return await self._async_finish(self._account_data(False, []))

    # ── Pași comuni ──

    async def _async_login(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Login. None = eroare, afișată în formularul apelant."""
        session = async_get_clientsession(self.hass)
        self._api = EonApiClient(session, self._username, self._password)
        try:
            logged_in = await self._api.async_login()
        except EonAuthError:
            errors["base"] = "auth_failed"
            return None
        except EonApiError as err:
            _LOGGER.warning("Login E·ON: %s", err)
            errors["base"] = "cannot_connect"
            return None
        if logged_in:
            return await self._async_after_login(errors)

        mfa = self._api.mfa_data or {}
        self._mfa_type = mfa.get("type") or "EMAIL"
        self._mfa_alternative = mfa.get("alternative_type") or ""
        if self._mfa_alternative and self._mfa_alternative != self._mfa_type:
            return await self.async_step_mfa_method()
        return await self.async_step_mfa()

    def _mfa_recipient(self) -> str:
        if self._mfa_type == "EMAIL":
            return mask_email(self._username)
        return (self._api.mfa_data or {}).get("recipient") or "—"

    async def async_step_mfa_method(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Email sau SMS (dacă E·ON le oferă pe ambele)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            chosen = user_input["mfa_method"]
            if chosen == self._mfa_type:
                return await self.async_step_mfa()
            try:
                sent = await self._api.async_mfa_resend(chosen)
            except EonApiError as err:
                _LOGGER.warning("Retrimitere cod 2FA E·ON: %s", err)
                sent = False
            if sent:
                self._mfa_type = chosen
                return await self.async_step_mfa()
            errors["base"] = "mfa_resend_failed"

        labels = {"EMAIL": f"Email ({mask_email(self._username)})", "SMS": "SMS"}
        options = [
            SelectOptionDict(value=kind, label=labels.get(kind, kind))
            for kind in (self._mfa_type, self._mfa_alternative)
        ]
        return self.async_show_form(
            step_id="mfa_method",
            data_schema=vol.Schema(
                {vol.Required("mfa_method", default=self._mfa_type): _select(options, False)}
            ),
            errors=errors,
        )

    async def async_step_mfa(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Codul 2FA."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                # Codul e de unică folosință: dacă a fost deja acceptat și doar
                # citirea contractelor a eșuat, nu îl mai trimitem
                ok = self._api.has_token or await self._api.async_mfa_complete(
                    user_input["code"].strip()
                )
            except EonApiError as err:
                _LOGGER.warning("Cod 2FA E·ON: %s", err)
                errors["base"] = "cannot_connect"
            else:
                if not ok:
                    errors["base"] = "mfa_failed"
                elif result := await self._async_after_login(errors):
                    return result
        return self.async_show_form(
            step_id="mfa",
            data_schema=vol.Schema({vol.Required("code"): str}),
            errors=errors,
            description_placeholders={
                "mfa_type": "email" if self._mfa_type == "EMAIL" else "SMS",
                "mfa_recipient": self._mfa_recipient(),
            },
        )

    async def async_step_select_contracts(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Contractele de monitorizat."""
        errors: dict[str, str] = {}
        if user_input is not None:
            select_all = user_input.get("select_all", False)
            selected = resolve_selection(
                select_all, user_input.get("selected_contracts", []), self._contracts
            )
            if selected:
                return await self._async_finish(self._account_data(select_all, selected))
            errors["base"] = "no_contract_selected"

        options = build_contract_options(self._contracts)
        select_all, current = self._current_selection()
        available = {option["value"] for option in options}
        return self.async_show_form(
            step_id="select_contracts",
            data_schema=vol.Schema(
                {
                    vol.Optional("select_all", default=select_all): bool,
                    vol.Optional(
                        "selected_contracts", default=[c for c in current if c in available]
                    ): _select(options, True),
                }
            ),
            errors=errors,
        )

    def _account_data(self, select_all: bool, selected: list[str]) -> dict[str, Any]:
        return {
            "username": self._username,
            "password": self._password,
            "update_interval": self._update_interval,
            "select_all": select_all,
            "selected_contracts": selected,
            "contract_metadata": build_contract_metadata(self._contracts),
            "account_only": not selected,
            "token_data": self._api.export_token_data(),
        }


class EonRomaniaConfigFlow(_EonLoginFlow, ConfigFlow, domain=DOMAIN):
    """Adăugarea contului și reautentificarea."""

    VERSION = 3

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Email și parolă."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._username = user_input["username"].strip()
            self._password = user_input["password"]
            self._update_interval = user_input["update_interval"]
            await self.async_set_unique_id(self._username.lower())
            self._abort_if_unique_id_configured()
            if result := await self._async_login(errors):
                return result
        return self.async_show_form(
            step_id="user", data_schema=_account_schema(self._username), errors=errors
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Sesiune expirată cu cod 2FA sau parolă schimbată."""
        self._username = entry_data["username"]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Parola, apoi codul 2FA dacă e cerut."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._password = user_input["password"]
            if result := await self._async_login(errors):
                return result
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required("password"): PASSWORD}),
            errors=errors,
            description_placeholders={"username": mask_email(self._username)},
        )

    async def _async_after_login(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """La reautentificare contractele rămân neschimbate."""
        if self.source != SOURCE_REAUTH:
            return await super()._async_after_login(errors)
        return self.async_update_reload_and_abort(
            self._get_reauth_entry(),
            data_updates={
                "password": self._password,
                "token_data": self._api.export_token_data(),
            },
        )

    async def _async_finish(self, account: dict[str, Any]) -> ConfigFlowResult:
        return self.async_create_entry(title=f"E·ON România ({self._username})", data=account)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> EonRomaniaOptionsFlow:
        """Fluxul „Configurare”."""
        return EonRomaniaOptionsFlow()


class EonRomaniaOptionsFlow(_EonLoginFlow, OptionsFlow):
    """Schimbarea contului, a intervalului și a contractelor."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Email, parolă și interval."""
        errors: dict[str, str] = {}
        current = self.config_entry.data
        if user_input is not None:
            self._username = user_input["username"].strip()
            self._password = user_input["password"]
            self._update_interval = user_input["update_interval"]
            if any(
                entry.entry_id != self.config_entry.entry_id
                and entry.unique_id == self._username.lower()
                for entry in self.hass.config_entries.async_entries(DOMAIN)
            ):
                errors["base"] = "already_configured"
            elif result := await self._async_login(errors):
                return result
        return self.async_show_form(
            step_id="init",
            data_schema=_account_schema(
                self._username or current.get("username", ""),
                current.get("update_interval", DEFAULT_UPDATE_INTERVAL),
            ),
            errors=errors,
        )

    def _current_selection(self) -> tuple[bool, list[str]]:
        data = self.config_entry.data
        return data.get("select_all", False), data.get("selected_contracts") or []

    async def _async_finish(self, account: dict[str, Any]) -> ConfigFlowResult:
        entry = self.config_entry
        changes: dict[str, Any] = {}
        if entry.data.get("username", "").lower() != self._username.lower():
            changes["title"] = f"E·ON România ({self._username})"
        self.hass.config_entries.async_update_entry(
            entry, data=account, unique_id=self._username.lower(), **changes
        )
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_create_entry(data=dict(entry.options))

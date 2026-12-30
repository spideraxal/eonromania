"""Client API pentru comunicarea cu E·ON România."""

import asyncio
import json
import logging
import time
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import (
    API_TIMEOUT,
    AUTH_VERIFY_SECRET,
    BAD_CREDENTIALS_CODE,
    HEADERS,
    HEADERS_WEB,
    INVALID_HEADER_CODE,
    MFA_REQUIRED_CODE,
    TOKEN_MAX_AGE,
    TOKEN_REFRESH_THRESHOLD,
    URL_CONSUMPTION_CONVENTION,
    URL_CONTRACT_DETAILS,
    URL_CONTRACTS_LIST,
    URL_GRAPHIC_CONSUMPTION,
    URL_INVOICE_BALANCE,
    URL_INVOICE_BALANCE_PROSUM,
    URL_INVOICES_PROSUM,
    URL_INVOICES_UNPAID,
    URL_LOGIN,
    URL_LOGIN_WEB,
    URL_METER_HISTORY,
    URL_METER_INDEX,
    URL_METER_SUBMIT,
    URL_MFA_LOGIN,
    URL_MFA_LOGIN_WEB,
    URL_MFA_RESEND,
    URL_PAYMENT_LIST,
    URL_REFRESH_TOKEN,
    URL_REFRESH_TOKEN_WEB,
    URL_RESCHEDULING_PLANS,
    URL_USER_DETAILS,
)
from .helpers import generate_verify_hmac

_LOGGER = logging.getLogger(__name__)


class EonError(Exception):
    """Eroare de bază pentru clientul E·ON."""


class EonApiError(EonError):
    """E·ON nu răspunde sau a răspuns cu o eroare (de obicei temporară)."""


class EonAuthError(EonError):
    """E·ON a respins email-ul sau parola."""


class EonMfaRequiredError(EonAuthError):
    """Sesiunea a expirat și contul cere cod 2FA (doar din interfață)."""


def _extract_access_token(data: dict) -> str | None:
    """Token-ul de acces din răspuns (fluxul mobil: access_token; web: accessToken/token)."""
    return data.get("access_token") or data.get("accessToken") or data.get("token")


def _as_dict(text: str) -> dict:
    """Corpul JSON ca dicționar; orice altceva devine dicționar gol."""
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _is_temporary(status: int) -> bool:
    """Coduri HTTP care nu spun nimic despre cont sau sesiune."""
    return status in (408, 429) or status >= 500


class EonApiClient:
    """Clasă pentru comunicarea cu API-ul E·ON România."""

    def __init__(self, session: ClientSession, username: str, password: str) -> None:
        """Inițializează clientul API cu o sesiune de tip ClientSession."""
        self._session = session
        self._username = username
        self._password = password
        self._timeout = ClientTimeout(total=API_TIMEOUT)

        self._access_token: str | None = None
        self._token_type: str = "Bearer"
        self._expires_in: int = 3600
        self._refresh_token: str | None = None
        self._id_token: str | None = None
        self._uuid: str | None = None
        self._token_obtained_at: float = 0.0
        # Crește la fiecare token nou: la 401 știm dacă alt apel l-a reînnoit deja
        self._token_generation: int = 0
        # Token-ul trebuie reînnoit înainte de următoarea cerere (îl păstrăm:
        # refresh-ul web are nevoie de el)
        self._force_refresh: bool = False
        self._auth_lock = asyncio.Lock()

        # Fluxul de autentificare: "mobile" (aplicația Myline) sau "web" (eon.ro/myline).
        # Header-ele tuturor cererilor urmează fluxul cu care s-a obținut token-ul.
        self._flow: str = "mobile"
        self._mfa_data: dict | None = None
        # Contul cere cod 2FA la login → în fundal NU mai facem login (ar trimite
        # un cod inutil); când sesiunea expiră se cere reautentificare din interfață.
        self._requires_mfa: bool = False
        # După un refuz nu mai repetăm login-ul în fundal (coduri 2FA în serie,
        # cont blocat); un client nou apare după reautentificare.
        self._mfa_blocked: bool = False
        self._auth_rejected: bool = False

    # ──────────────────────────────────────────
    # Token
    # ──────────────────────────────────────────

    @property
    def has_token(self) -> bool:
        """True dacă există un token (nu garantează că e valid)."""
        return self._access_token is not None

    @property
    def mfa_data(self) -> dict | None:
        """Datele sesiunii 2FA (uuid, type, recipient etc.) sau None."""
        return self._mfa_data

    @property
    def _headers(self) -> dict[str, str]:
        """Header-ele fluxului de autentificare curent."""
        return HEADERS_WEB if self._flow == "web" else HEADERS

    def is_token_likely_valid(self) -> bool:
        """Verifică dacă tokenul există ȘI nu a depășit durata estimată."""
        if self._access_token is None or self._force_refresh:
            return False
        if self._expires_in > TOKEN_REFRESH_THRESHOLD:
            max_age = self._expires_in - TOKEN_REFRESH_THRESHOLD
        else:
            max_age = TOKEN_MAX_AGE
        return time.monotonic() - self._token_obtained_at < max_age

    def export_token_data(self) -> dict | None:
        """Exportă sesiunea, ca să poată fi refolosită după o repornire (fără alt cod 2FA).

        Salvăm ora reală a obținerii: time.monotonic() se resetează la repornire.
        """
        if self._access_token is None:
            return None
        return {
            "access_token": self._access_token,
            "token_type": self._token_type,
            "expires_in": self._expires_in,
            "refresh_token": self._refresh_token,
            "id_token": self._id_token,
            "uuid": self._uuid,
            "obtained_at_wallclock": time.time() - (time.monotonic() - self._token_obtained_at),
            "auth_flow": self._flow,
            "requires_mfa": self._requires_mfa,
        }

    def inject_token(self, token_data: dict) -> None:
        """Preia o sesiune salvată cu export_token_data()."""
        self._access_token = token_data.get("access_token")
        self._token_type = token_data.get("token_type") or "Bearer"
        self._expires_in = int(token_data.get("expires_in") or 3600)
        self._refresh_token = token_data.get("refresh_token")
        self._id_token = token_data.get("id_token")
        self._uuid = token_data.get("uuid")
        self._flow = "web" if token_data.get("auth_flow") == "web" else "mobile"
        self._requires_mfa = bool(token_data.get("requires_mfa"))

        obtained = token_data.get("obtained_at_wallclock")
        age = max(0.0, time.time() - obtained) if obtained else 0.0
        self._token_obtained_at = time.monotonic() - age
        # Format vechi, fără oră: nu știm cât e de vechi, deci îl reînnoim
        self._force_refresh = not obtained

        self._token_generation += 1
        self._mfa_blocked = False
        self._auth_rejected = False
        self._mfa_data = None

    def _apply_token_data(self, data: dict) -> None:
        """Aplică datele de token din răspunsul API (login, 2FA sau refresh).

        Fluxul web poate întoarce câmpurile în camelCase și poate să nu repete
        refresh_token-ul — în acest caz îl păstrăm pe cel existent.
        """
        self._access_token = _extract_access_token(data)
        self._token_type = data.get("token_type") or data.get("tokenType") or "Bearer"
        self._expires_in = int(data.get("expires_in") or data.get("expiresIn") or 3600)
        self._refresh_token = (
            data.get("refresh_token") or data.get("refreshToken") or self._refresh_token
        )
        self._id_token = data.get("idToken") or data.get("id_token") or self._id_token
        self._uuid = data.get("uuid") or self._uuid
        self._token_obtained_at = time.monotonic()
        self._token_generation += 1
        self._force_refresh = False
        self._auth_rejected = False

    def _clear_tokens(self) -> None:
        """Uită sesiunea curentă."""
        self._access_token = None
        self._refresh_token = None
        self._id_token = None
        self._uuid = None
        self._force_refresh = False

    # ──────────────────────────────────────────
    # Autentificare
    # ──────────────────────────────────────────

    async def async_login(self) -> bool:
        """Login cu email și parolă.

        True = avem token. False = E·ON a trimis un cod 2FA (vezi mfa_data).
        EonAuthError = email sau parolă greșite. EonApiError = E·ON nu răspunde
        sau a refuzat cererea din alt motiv.

        Se folosește fluxul mobil; dacă E·ON îi respinge header-ele (6075), se
        încearcă fluxul web Myline.
        """
        self._mfa_data = None
        self._auth_rejected = False

        attempts = (
            (
                "mobile",
                URL_LOGIN,
                HEADERS,
                {
                    "username": self._username,
                    "password": self._password,
                    "verify": generate_verify_hmac(self._username, AUTH_VERIFY_SECRET),
                },
            ),
            (
                "web",
                URL_LOGIN_WEB,
                HEADERS_WEB,
                {
                    "username": self._username,
                    "password": self._password,
                    "rememberMe": True,
                },
            ),
        )
        for flow, url, headers, payload in attempts:
            status, text = await self._send("POST", url, f"login {flow}", headers, payload)
            data = _as_dict(text)

            if status == 200 and _extract_access_token(data):
                self._flow = flow
                self._apply_token_data(data)
                return True

            code = str(data.get("code") or "")
            if code == MFA_REQUIRED_CODE:
                self._flow = flow
                self._requires_mfa = True
                self._mfa_data = {
                    "uuid": data.get("description"),  # UUID-ul sesiunii 2FA
                    "type": data.get("secondFactorType") or "EMAIL",
                    "alternative_type": data.get("secondFactorAlternativeType") or "",
                    "recipient": data.get("secondFactorRecipient") or "",
                }
                _LOGGER.debug("Contul E·ON cere cod 2FA (%s)", self._mfa_data["type"])
                return False
            if code == BAD_CREDENTIALS_CODE:
                self._auth_rejected = True
                raise EonAuthError("E·ON a respins email-ul sau parola")
            if code == INVALID_HEADER_CODE and flow == "mobile":
                _LOGGER.debug("E·ON a respins fluxul mobil (6075); se încearcă fluxul web")
                continue
            raise EonApiError(f"Login E·ON eșuat: HTTP {status}, cod {code or 'necunoscut'}")
        raise EonApiError("Login E·ON eșuat")  # pragma: no cover

    async def async_mfa_complete(self, code: str) -> bool:
        """Trimite codul 2FA. False = cod greșit sau expirat."""
        if not self._mfa_data or not self._mfa_data.get("uuid"):
            return False
        payload: dict[str, Any] = {"uuid": self._mfa_data["uuid"], "code": code}
        if self._flow == "web":
            url = URL_MFA_LOGIN_WEB
        else:
            url = URL_MFA_LOGIN
            payload |= {"interval": None, "type": None}

        status, text = await self._send("POST", url, "cod 2FA", self._headers, payload)
        data = _as_dict(text)
        if status == 200 and _extract_access_token(data):
            self._apply_token_data(data)
            self._mfa_data = None
            self._mfa_blocked = False
            return True
        if _is_temporary(status):
            raise EonApiError(f"Verificarea codului 2FA a eșuat: HTTP {status}")
        _LOGGER.debug("Cod 2FA respins: HTTP %s, cod %s", status, data.get("code"))
        return False

    async def async_mfa_resend(self, mfa_type: str) -> bool:
        """Retrimite codul 2FA prin "SMS" sau "EMAIL"."""
        if not self._mfa_data or not self._mfa_data.get("uuid"):
            return False
        payload = {
            "uuid": self._mfa_data["uuid"],
            "secondFactorValidity": None,
            "type": mfa_type,
            "action": "AUTHORIZATION",
            "recipient": None,
        }
        status, text = await self._send(
            "POST", URL_MFA_RESEND, "retrimitere cod 2FA", self._headers, payload
        )
        if status != 200:
            _LOGGER.debug("Codul 2FA nu a putut fi retrimis: HTTP %s", status)
            return False
        data = _as_dict(text)
        self._mfa_data["uuid"] = data.get("uuid") or self._mfa_data["uuid"]
        self._mfa_data["recipient"] = data.get("recipient") or self._mfa_data["recipient"]
        self._mfa_data["type"] = mfa_type
        return True

    async def _async_refresh_token(self) -> bool:
        """Reînnoiește sesiunea. False = E·ON a refuzat-o; EonApiError = nu știm.

        Diferența contează: la o pană de rețea păstrăm sesiunea, altfel un cont
        cu 2FA ar trebui reautentificat manual după fiecare întrerupere.
        """
        attempts: list[tuple[str, dict]] = []
        if self._flow == "mobile" and self._refresh_token:
            attempts.append((URL_REFRESH_TOKEN, {"refreshToken": self._refresh_token}))
        if self._access_token:
            attempts.append((URL_REFRESH_TOKEN_WEB, {"token": self._access_token}))

        for url, payload in attempts:
            status, text = await self._send(
                "POST", url, "reînnoire sesiune", self._headers, payload
            )
            data = _as_dict(text)
            if status == 200 and _extract_access_token(data):
                self._apply_token_data(data)
                return True
            if _is_temporary(status):
                raise EonApiError(f"Reînnoirea sesiunii E·ON a eșuat: HTTP {status}")
            _LOGGER.debug("Reînnoirea sesiunii a fost refuzată: HTTP %s", status)
        return False

    async def async_ensure_authenticated(self) -> None:
        """Asigură un token valid: reînnoire, apoi login complet.

        Un singur apel face treaba; celelalte cereri paralele îi așteaptă rezultatul.
        """
        if self.is_token_likely_valid():
            return
        async with self._auth_lock:
            if self.is_token_likely_valid():
                return
            if self._mfa_blocked:
                raise EonMfaRequiredError("Contul E·ON cere un cod 2FA")
            if self._auth_rejected:
                raise EonAuthError("E·ON a respins email-ul sau parola")
            if await self._async_refresh_token():
                return
            if self._requires_mfa:
                self._mfa_blocked = True
                raise EonMfaRequiredError("Sesiunea E·ON a expirat și contul cere un cod 2FA")
            self._clear_tokens()
            if not await self.async_login():
                self._mfa_blocked = True
                raise EonMfaRequiredError("Contul E·ON cere un cod 2FA")

    # ──────────────────────────────────────────
    # Date
    # ──────────────────────────────────────────

    async def async_fetch_user_details(self) -> Any:
        """Datele personale ale utilizatorului."""
        return await self._request("GET", URL_USER_DETAILS, "date personale")

    async def async_fetch_contracts_list(self, collective_contract: str | None = None) -> list[dict]:
        """Contractele contului sau subcontractele unui contract colectiv/DUO."""
        url = URL_CONTRACTS_LIST
        if collective_contract:
            url = f"{url}?collectiveContract={collective_contract}"
        result = await self._request("GET", url, "listă contracte")
        if not result:
            return []
        if not isinstance(result, list):
            raise EonApiError("Răspuns neașteptat pentru lista de contracte")
        return [c for c in result if isinstance(c, dict)]

    async def async_fetch_contract_details(self, account_contract: str) -> Any:
        """Detaliile unui contract."""
        url = URL_CONTRACT_DETAILS.format(accountContract=account_contract)
        return await self._request("GET", f"{url}?includeMeterReading=true", "detalii contract")

    async def async_fetch_invoices_unpaid(self, account_contract: str) -> Any:
        """Facturile neachitate."""
        url = f"{URL_INVOICES_UNPAID}?accountContract={account_contract}&status=unpaid"
        return await self._request("GET", url, "facturi neachitate")

    async def async_fetch_invoice_balance(self, account_contract: str) -> Any:
        """Soldul contractului."""
        url = f"{URL_INVOICE_BALANCE}?accountContract={account_contract}"
        return await self._request("GET", url, "sold")

    async def async_fetch_invoice_balance_prosum(self, account_contract: str) -> Any:
        """Soldul de prosumator."""
        url = f"{URL_INVOICE_BALANCE_PROSUM}?accountContract={account_contract}"
        return await self._request("GET", url, "sold prosumator")

    async def async_fetch_invoices_prosum(self, account_contract: str, max_pages: int) -> list:
        """Facturile de prosumator."""
        return await self._paginated(
            URL_INVOICES_PROSUM, account_contract, "facturi prosumator", max_pages
        )

    async def async_fetch_payments(self, account_contract: str, max_pages: int) -> list:
        """Plățile."""
        return await self._paginated(URL_PAYMENT_LIST, account_contract, "plăți", max_pages)

    async def async_fetch_rescheduling_plans(self, account_contract: str) -> Any:
        """Planurile de eșalonare."""
        url = f"{URL_RESCHEDULING_PLANS}?accountContract={account_contract}"
        return await self._request("GET", url, "planuri de eșalonare")

    async def async_fetch_graphic_consumption(self, account_contract: str) -> Any:
        """Graficul consumului facturat."""
        url = URL_GRAPHIC_CONSUMPTION.format(accountContract=account_contract)
        return await self._request("GET", url, "grafic consum")

    async def async_fetch_meter_index(self, account_contract: str) -> Any:
        """Indexul curent și perioada de citire."""
        url = URL_METER_INDEX.format(accountContract=account_contract)
        return await self._request("GET", url, "index curent")

    async def async_fetch_meter_history(self, account_contract: str) -> Any:
        """Istoricul citirilor."""
        url = URL_METER_HISTORY.format(accountContract=account_contract)
        return await self._request("GET", url, "istoric citiri")

    async def async_fetch_consumption_convention(self, account_contract: str) -> Any:
        """Convenția de consum."""
        url = URL_CONSUMPTION_CONVENTION.format(accountContract=account_contract)
        return await self._request("GET", url, "convenție consum")

    async def async_submit_meter_index(self, account_contract: str, indexes: list[dict]) -> Any:
        """Trimite indexul contorului. Orice eșec ridică EonError."""
        payload = {
            "accountContract": account_contract,
            "channel": "MOBILE",
            "indexes": indexes,
        }
        return await self._request("POST", URL_METER_SUBMIT, "trimitere index", payload)

    # ──────────────────────────────────────────
    # Cereri HTTP
    # ──────────────────────────────────────────

    async def _send(
        self, method: str, url: str, label: str, headers: dict, payload: dict | None = None
    ) -> tuple[int, str]:
        """Trimite o cerere. Întoarce (cod HTTP, corp); EonApiError dacă nu există răspuns."""
        kwargs: dict[str, Any] = {"headers": headers, "timeout": self._timeout}
        if payload is not None:
            kwargs["json"] = payload
        try:
            async with self._session.request(method, url, **kwargs) as resp:
                text = await resp.text()
                _LOGGER.debug("E·ON %s: HTTP %s", label, resp.status)
                return resp.status, text
        except TimeoutError as err:
            raise EonApiError(f"E·ON nu a răspuns la timp ({label})") from err
        except ClientError as err:
            raise EonApiError(f"E·ON nu poate fi contactat ({label}): {err}") from err

    async def _request(
        self, method: str, url: str, label: str, payload: dict | None = None
    ) -> Any:
        """Cerere autentificată; la 401 reînnoiește sesiunea și reîncearcă o dată."""
        for attempt in (1, 2):
            await self.async_ensure_authenticated()
            generation = self._token_generation
            headers = {
                **self._headers,
                "Authorization": f"{self._token_type} {self._access_token}",
            }
            status, text = await self._send(method, url, label, headers, payload)
            if status != 401 or attempt == 2:
                break
            # Dacă alt apel a reînnoit deja token-ul, doar reîncercăm
            if self._token_generation == generation:
                self._force_refresh = True

        if not 200 <= status < 300:
            code = _as_dict(text).get("code")
            raise EonApiError(f"E·ON a răspuns cu HTTP {status}, cod {code} ({label})")
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except ValueError as err:
            raise EonApiError(f"E·ON a trimis un răspuns invalid ({label})") from err

    async def _paginated(
        self, base_url: str, account_contract: str, label: str, max_pages: int
    ) -> list:
        """Adună paginile. O pagină eșuată ridică eroare: nu întoarcem liste incomplete."""
        results: list = []
        for page in range(1, max_pages + 1):
            data = await self._request(
                "GET", f"{base_url}?accountContract={account_contract}&page={page}", label
            )
            if not isinstance(data, dict):
                break
            results.extend(i for i in data.get("list") or [] if isinstance(i, dict))
            if not data.get("hasNext"):
                break
        return results

"""Teste cu un server E·ON simulat. Toate datele sunt inventate."""

import json
import re
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse

from custom_components.eonromania import async_remove_config_entry_device
from custom_components.eonromania.const import DOMAIN
from custom_components.eonromania.diagnostics import async_get_config_entry_diagnostics

USER = "ana.test@example.com"
PASSWORD = "parola-test"
GAS = "009000000001"
POWER = "009000000002"
DUO = "009000000009"
CODE = "123456"

ADDRESS = {
    "street": {"streetType": {"label": "Strada"}, "streetName": "EXEMPLULUI"},
    "streetNumber": "1",
    "locality": {"localityName": "Orașul Test", "countyCode": "CJ"},
}


def meter(old=1000, current=None, number="TEST-1", in_period=False):
    return {
        "readingPeriod": {
            "startDate": "2026-03-20",
            "endDate": "2026-03-28",
            "inPeriod": in_period,
            "allowedReading": in_period,
        },
        "indexDetails": {
            "devices": [
                {
                    "deviceNumber": number,
                    "indexes": [{"ablbelnr": "SAP1", "oldValue": old, "currentValue": current}],
                }
            ]
        },
    }


class FakeEon:
    """Serverul E·ON: ține sesiunea, răspunsurile și cererile primite."""

    def __init__(self, mocker):
        self.password = PASSWORD
        self.mfa = False
        self.alternative = ""
        self.reject_mobile = False
        self.tokens = 0
        self.valid_token = None
        self.refresh_status = 200
        self.login_status = 200
        self.calls = []
        self.bodies = {}
        # cale (sau început de cale) → cod HTTP de eroare
        self.errors = {}
        self.contracts = [
            {"accountContract": GAS, "utilityType": "02", "consumptionPointAddress": ADDRESS},
            {"accountContract": POWER, "utilityType": "01", "consumptionPointAddress": ADDRESS},
        ]
        self.subcontracts = []
        self.balance = {"balance": 120.5, "refund": False, "date": "01.03.2026"}
        self.unpaid = [{"issuedValue": 120.5, "balanceValue": 120.5, "maturityDate": "20.03.2026"}]
        self.prosum_balance = {"balance": 0}
        self.payments = [[{"paymentDate": "2026-02-10T00:00:00", "value": 80}]]
        self.meters = {GAS: meter(), POWER: meter(5000, number="TEST-2")}
        self.graphic = {
            "um": "m3",
            "consumption": [
                {"year": 2026, "month": 1, "consumptionValue": 50, "consumptionValueDayValue": 1.6}
            ],
        }
        for method in ("get", "post"):
            mocker.request(method, re.compile(r"https://api2\.eon\.ro/.*"), side_effect=self.handle)

    def count(self, part):
        return sum(part in path for path in self.calls)

    def _token(self):
        self.tokens += 1
        self.valid_token = f"acces-{self.tokens}"
        return 200, {
            "access_token": self.valid_token,
            "refresh_token": f"reinnoire-{self.tokens}",
            "expires_in": 3600,
        }

    async def handle(self, method, url, data):
        parsed = urlparse(str(url))
        path, query = parsed.path, parse_qs(parsed.query)
        self.calls.append(path)
        body = data if isinstance(data, dict) else json.loads(data) if data else {}
        self.bodies[path] = body
        status, answer = self.answer(path, query, body)
        if isinstance(status, Exception):
            raise status
        return AiohttpClientMockResponse(
            method, url, status=status, text="" if answer is None else json.dumps(answer)
        )

    def answer(self, path, query, body):
        if path.endswith(("/userauth/mobile-login", "/userauth/login")):
            if self.login_status != 200:
                return self.login_status, {}
            if self.reject_mobile and path.endswith("mobile-login"):
                return 400, {"code": "6075"}
            if body["password"] != self.password:
                return 400, {"code": "6101"}
            if self.mfa:
                return 400, {
                    "code": "6054",
                    "description": "sesiune-1",
                    "secondFactorType": "EMAIL",
                    "secondFactorAlternativeType": self.alternative,
                }
            return self._token()
        if path.endswith("/second-factor-auth/resend-code"):
            return 200, {"uuid": "sesiune-2", "recipient": "07xx"}
        if "/second-factor-auth/" in path:
            return self._token() if body["code"] == CODE else (400, {"code": "1"})
        if "refresh-token" in path:
            if self.refresh_status == "timeout":
                return TimeoutError(), None
            return self._token() if self.refresh_status == 200 else (self.refresh_status, {})

        for part, status in self.errors.items():
            if part in path:
                return status, {"code": "x"}
        contract = (query.get("accountContract") or [None])[0]
        if path.endswith("/account-contracts/list"):
            return 200, self.subcontracts if "collectiveContract" in query else self.contracts
        if "/account-contracts/" in path:
            code = path.rsplit("/", 1)[1]
            return 200, {"accountContract": code, "consumptionPointAddress": ADDRESS}
        if path.endswith("/invoices/list"):
            return 200, self.unpaid
        if path.endswith("/invoices/list-prosum"):
            return 200, {"list": [], "hasNext": False}
        if path.endswith("/invoices/invoice-balance"):
            return 200, self.balance
        if path.endswith("/invoices/invoice-balance-prosum"):
            return 200, self.prosum_balance
        if path.endswith("/payments/payment-list"):
            page = int(query["page"][0])
            return 200, {"list": self.payments[page - 1], "hasNext": page < len(self.payments)}
        if path.endswith("/rescheduling-plans"):
            return 200, []
        if "/graphic-consumption/" in path:
            return 200, self.graphic
        if path.endswith("/meter-reading/index"):
            return 200, {"ok": True}
        if path.endswith("/index"):
            return 200, self.meters[path.split("/")[-2]]
        if path.endswith("/history"):
            return 200, {
                "history": [
                    {
                        "year": 2026,
                        "meters": [
                            {"indexes": [{"readings": [
                                {"month": 2, "value": 1000, "readingType": "02"},
                                {"month": 1, "value": 950, "readingType": "01"},
                            ]}]}
                        ],
                    }
                ]
            }
        if "/consumption-convention/" in path:
            return 200, [{"conventionLine": {"valueMonth1": 10}, "unitMeasure": "M3"}]
        if path.endswith("/users/user-details"):
            return 200, {"firstName": "Ana", "lastName": "Test", "email": USER}
        raise AssertionError(f"cerere neașteptată: {path} {contract}")


@pytest.fixture
async def eon(hass, aioclient_mock, freezer):
    await hass.config.async_set_time_zone("Europe/Bucharest")
    freezer.move_to("2026-03-10 09:00:00+00:00")
    return FakeEon(aioclient_mock)


def make_entry(hass, contracts=(GAS,), **extra):
    data = {
        "username": USER,
        "password": PASSWORD,
        "update_interval": 21600,
        "select_all": False,
        "selected_contracts": list(contracts),
        "contract_metadata": {
            GAS: {"utility_type": "02", "is_collective": False},
            POWER: {"utility_type": "01", "is_collective": False},
            DUO: {"utility_type": "00", "is_collective": True},
        },
        **extra,
    }
    entry = MockConfigEntry(domain=DOMAIN, version=3, unique_id=USER, title="E·ON", data=data)
    entry.add_to_hass(hass)
    return entry


async def setup(hass, *args, **kwargs):
    entry = make_entry(hass, *args, **kwargs)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def tick(hass, freezer, hours=6, times=1):
    for _ in range(times):
        freezer.tick(timedelta(hours=hours, minutes=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


def state(hass, name, code=GAS):
    found = hass.states.get(f"sensor.eonromania_{code}_{name}")
    return found.state if found else None


def reauth_flows(hass):
    return [
        f for f in hass.config_entries.flow.async_progress() if f["context"]["source"] == SOURCE_REAUTH
    ]


def saved_token(**extra):
    return {
        "access_token": "vechi",
        "refresh_token": "reinnoire-0",
        "expires_in": 3600,
        "obtained_at_wallclock": time.time() - 7200,
        **extra,
    }


# ── Senzori ──────────────────────────────────


async def test_individual_contract(hass, eon):
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert state(hass, "date_contract") == GAS
    assert state(hass, "sold_factura") == "Da"
    balance = hass.states.get(f"sensor.eonromania_{GAS}_sold_factura")
    assert balance.attributes["Sold"] == "120,50 lei"
    assert state(hass, "factura_restanta") == "Da"
    assert state(hass, "conventie_consum") == "Da"
    assert state(hass, "citire_permisa") == "Nu"
    assert state(hass, "arhiva_plati_2026") == "1"
    assert state(hass, "arhiva_consum_gaz_2026") == "50"
    assert state(hass, "arhiva_index_gaz_2026") == "2"
    assert state(hass, "sold_prosumator") is None
    index = hass.states.get(f"sensor.eonromania_{GAS}_index_gaz")
    assert index.state == "1000"
    assert index.attributes["device_class"] == "gas"
    assert index.attributes["state_class"] == "total_increasing"
    assert index.attributes["unit_of_measurement"] == "m³"
    unpaid = hass.states.get(f"sensor.eonromania_{GAS}_factura_restanta").attributes
    assert unpaid["Factură 1"] == "Sumă de 120,50 lei scadentă pe luna martie (10 zile)"


async def test_unique_ids_match_the_original(hass, eon):
    """ID-urile din 4.1.4 rămân, ca istoricul și automatizările să nu se piardă."""
    await setup(hass)
    registry = er.async_get(hass)
    for platform, unique_id in (
        ("sensor", f"eonromania_sold_factura_{GAS}"),
        ("sensor", f"eonromania_index_curent_{GAS}"),
        ("sensor", f"eonromania_citire_permisa_{GAS}"),
        ("sensor", f"eonromania_arhiva_plati_{GAS}_2026"),
        ("button", f"eonromania_trimite_index_{GAS}"),
    ):
        assert registry.async_get_entity_id(platform, DOMAIN, unique_id), unique_id


async def test_electricity_unit_without_consumption_chart(hass, eon):
    eon.errors["graphic-consumption"] = 500
    await setup(hass, [POWER])
    index = hass.states.get(f"sensor.eonromania_{POWER}_index_energie_electrica")
    assert index.state == "5000"
    assert index.attributes["unit_of_measurement"] == "kWh"
    assert hass.states.get(f"button.eonromania_{POWER}_trimite_index_energie_electrica")


async def test_duo_contract(hass, eon):
    eon.subcontracts = eon.contracts
    await setup(hass, [DUO])
    assert state(hass, "index_gaz", GAS) == "1000"
    assert state(hass, "index_energie_electrica", POWER) == "5000"
    assert state(hass, "conventie_consum", DUO) == "Da"
    details = hass.states.get(f"sensor.eonromania_{DUO}_date_contract").attributes
    assert details["Număr subcontracte"] == 2
    assert hass.states.get(f"button.eonromania_{GAS}_trimite_index_gaz")
    assert hass.states.get(f"button.eonromania_{POWER}_trimite_index_energie_electrica")


@pytest.mark.parametrize(
    ("old", "current", "shown"), [(1000, 1012, "1012"), (1030, 1012, "1030"), (None, None, "unknown")]
)
async def test_index_is_the_newest_reading(hass, eon, old, current, shown):
    """Un index transmis înainte de citirea distribuitorului nu o ascunde pe aceasta."""
    eon.meters[GAS] = meter(old, current)
    await setup(hass)
    assert state(hass, "index_gaz") == shown


async def test_second_meter_gets_its_own_sensor(hass, eon):
    eon.meters[GAS]["indexDetails"]["devices"].append(
        {"deviceNumber": "TEST-9", "indexes": [{"oldValue": 7}]}
    )
    await setup(hass)
    assert state(hass, "index_gaz") == "1000"
    assert state(hass, "index_gaz_test_9") == "7"


async def test_account_without_contracts(hass, eon):
    await setup(hass, [], account_only=True)
    found = hass.states.get("sensor.eonromania_ana_test_example_com_date_personale")
    assert found.state == "Ana Test"
    assert found.attributes["nume"] == "Test"


async def test_paid_invoices(hass, eon):
    eon.balance = {"balance": 0}
    eon.unpaid = []
    await setup(hass)
    assert state(hass, "sold_factura") == "Nu"
    assert state(hass, "factura_restanta") == "Nu"


# ── Erori ale serverului ─────────────────────


async def test_failed_request_is_unknown_not_no(hass, eon, freezer):
    """O cerere eșuată nu înseamnă „nu ai nimic de plată”."""
    eon.errors = {"invoice-balance": 500, "invoices/list": 500}
    await setup(hass)
    assert state(hass, "sold_factura") == "unknown"
    assert state(hass, "factura_restanta") == "unknown"
    eon.errors = {}
    await tick(hass, freezer)
    assert state(hass, "sold_factura") == "Da"


async def test_failed_request_keeps_last_value(hass, eon, freezer):
    await setup(hass)
    eon.errors = {"invoice-balance": 500, "/index": 500}
    await tick(hass, freezer)
    assert state(hass, "sold_factura") == "Da"
    assert state(hass, "index_gaz") == "1000"


async def test_failed_payments_are_retried_next_time(hass, eon, freezer):
    """În 4.1.4, un singur eșec oprea plățile până la repornire."""
    eon.errors = {"payment-list": 500}
    await setup(hass)
    assert state(hass, "arhiva_plati_2026") is None
    eon.errors = {}
    await tick(hass, freezer)
    assert state(hass, "arhiva_plati_2026") == "1"


async def test_failed_page_does_not_give_a_partial_list(hass, eon, freezer):
    eon.payments = [[{"paymentDate": "2026-02-10T00:00:00", "value": 80}], [
        {"paymentDate": "2026-01-10T00:00:00", "value": 20}
    ]]
    await setup(hass)
    found = hass.states.get(f"sensor.eonromania_{GAS}_arhiva_plati_2026")
    assert found.state == "2"
    assert found.attributes["Sumă totală"] == "100,00 lei"


async def test_archives_follow_new_data_and_new_year(hass, eon, freezer):
    await setup(hass)
    eon.graphic["consumption"] += [
        {"year": 2026, "month": 2, "consumptionValue": 30, "consumptionValueDayValue": 1},
        {"year": 2027, "month": 1, "consumptionValue": 9, "consumptionValueDayValue": 1},
    ]
    await tick(hass, freezer, times=4)
    assert state(hass, "arhiva_consum_gaz_2026") == "80"
    assert state(hass, "arhiva_consum_gaz_2027") == "9"


async def test_archives_keep_the_previous_year(hass, eon):
    """Anul trecut rămâne disponibil și după o repornire; anii mai vechi nu."""
    eon.payments = [
        [{"paymentDate": f"{year}-02-10T00:00:00", "value": 80}] for year in (2027, 2026, 2025, 2024)
    ]
    eon.graphic["consumption"] += [
        {"year": year, "month": 1, "consumptionValue": 9, "consumptionValueDayValue": 1}
        for year in (2025, 2024)
    ]
    original = eon.answer

    def answer(path, query, body):
        status, data = original(path, query, body)
        if path.endswith("/history"):
            data["history"] += [{**data["history"][0], "year": year} for year in (2025, 2024)]
        return status, data

    eon.answer = answer
    await setup(hass)
    assert state(hass, "arhiva_plati_2027") == "1"
    assert state(hass, "arhiva_plati_2026") == "1"
    assert state(hass, "arhiva_plati_2025") is None
    assert state(hass, "arhiva_consum_gaz_2026") == "50"
    assert state(hass, "arhiva_consum_gaz_2025") == "9"
    assert state(hass, "arhiva_consum_gaz_2024") is None
    assert state(hass, "arhiva_index_gaz_2025") == "2"
    assert state(hass, "arhiva_index_gaz_2024") is None


async def test_prosumer_sensors_appear_later(hass, eon, freezer):
    await setup(hass)
    eon.prosum_balance = {"balance": -40}
    await tick(hass, freezer, times=4)
    found = hass.states.get(f"sensor.eonromania_{GAS}_sold_prosumator")
    assert found.state == "Nu"
    assert found.attributes["Sold"] == "40,00 lei (credit)"


async def test_server_down_at_start(hass, eon):
    eon.login_status = 503
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_one_bad_contract_does_not_stop_the_other(hass, eon, freezer):
    eon.errors = {f"account-contracts/{POWER}": 500, f"{POWER}/index": 500}
    entry = await setup(hass, [GAS, POWER])
    assert entry.state is ConfigEntryState.LOADED
    assert state(hass, "sold_factura") == "Da"
    assert state(hass, "sold_factura", POWER) is None
    eon.errors = {}
    # După eșec se reîncearcă în 30 de minute, nu după 6 ore
    await tick(hass, freezer, hours=0.5)
    assert state(hass, "sold_factura", POWER) == "Da"


# ── Sesiune și 2FA ───────────────────────────


async def test_token_is_saved_and_refreshed(hass, eon, freezer):
    entry = await setup(hass)
    assert entry.data["token_data"]["refresh_token"] == "reinnoire-1"
    await tick(hass, freezer)
    assert entry.data["token_data"]["refresh_token"] == "reinnoire-2"
    assert eon.count("mobile-login") == 1
    assert entry.state is ConfigEntryState.LOADED


async def test_expired_token_during_requests(hass, eon):
    """401 la mai multe cereri paralele → o singură reînnoire."""
    entry = make_entry(hass, token_data=saved_token(obtained_at_wallclock=time.time()))
    original = eon.answer

    def answer(path, query, body):
        if "/users/" not in path and eon.valid_token is None:
            return 401, {}
        return original(path, query, body)

    eon.answer = answer
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, "sold_factura") == "Da"
    assert eon.count("refresh-token") == 1
    assert eon.count("mobile-login") == 0


async def test_outage_does_not_end_a_2fa_session(hass, eon, freezer):
    """În 4.1.4, o pană de rețea la reînnoire cerea un cod 2FA nou."""
    entry = await setup(hass, token_data=saved_token(requires_mfa=True))
    assert entry.state is ConfigEntryState.LOADED
    for problem in ("timeout", 503):
        eon.refresh_status = problem
        await tick(hass, freezer)
        assert state(hass, "sold_factura") == "unavailable"
        assert not reauth_flows(hass)
        eon.refresh_status = 200
        await tick(hass, freezer)
        assert state(hass, "sold_factura") == "Da"
    assert eon.count("mobile-login") == 0


async def test_refused_2fa_session_asks_once(hass, eon, freezer):
    """Sesiune refuzată + cont cu 2FA → reautentificare, fără login în fundal."""
    eon.refresh_status = 400
    entry = await setup(hass, token_data=saved_token(requires_mfa=True))
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1
    assert eon.count("mobile-login") == 0


async def test_changed_password_is_not_hammered(hass, eon, freezer):
    await setup(hass)
    eon.password = "alta"
    eon.refresh_status = 400
    await tick(hass, freezer, times=3)
    assert len(reauth_flows(hass)) == 1
    assert eon.count("mobile-login") == 2  # cel inițial + un singur refuz


async def test_web_login_when_mobile_is_rejected(hass, eon):
    eon.reject_mobile = True
    entry = await setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["token_data"]["auth_flow"] == "web"


# ── Trimiterea indexului ─────────────────────


async def press(hass):
    await hass.services.async_call(
        "button", "press", {"entity_id": f"button.eonromania_{GAS}_trimite_index_gaz"}, blocking=True
    )


async def test_submit_index(hass, eon):
    await setup(hass)
    hass.states.async_set("input_number.gas_meter_reading", "1010.0")
    await press(hass)
    path = next(p for p in eon.calls if p.endswith("/meter-reading/index"))
    assert eon.bodies[path] == {
        "accountContract": GAS,
        "channel": "MOBILE",
        "indexes": [{"ablbelnr": "SAP1", "indexValue": 1010}],
    }


@pytest.mark.parametrize("value", [None, "unknown", "0", "999"])
async def test_wrong_index_is_not_sent(hass, eon, value):
    await setup(hass)
    if value is not None:
        hass.states.async_set("input_number.gas_meter_reading", value)
    with pytest.raises(HomeAssistantError):
        await press(hass)
    assert not eon.count("/meter-reading/index")


async def test_refused_index_is_an_error(hass, eon):
    await setup(hass)
    eon.errors = {"/meter-reading/index": 400}
    hass.states.async_set("input_number.gas_meter_reading", "1010")
    with pytest.raises(HomeAssistantError, match="nu a fost trimis"):
        await press(hass)


# ── Configurare ──────────────────────────────


async def start(hass, password=PASSWORD):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": USER, "password": password, "update_interval": 21600}
    )


async def test_add_account(hass, eon):
    result = await start(hass)
    assert result["step_id"] == "select_contracts"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"select_all": False, "selected_contracts": []}
    )
    assert result["errors"] == {"base": "no_contract_selected"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"select_all": False, "selected_contracts": [GAS]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["selected_contracts"] == [GAS]
    await hass.async_block_till_done()
    assert state(hass, "sold_factura") == "Da"
    assert eon.count("mobile-login") == 1  # sesiunea din configurare e refolosită


async def test_add_account_with_2fa_by_sms(hass, eon):
    eon.mfa = True
    eon.alternative = "SMS"
    result = await start(hass)
    assert result["step_id"] == "mfa_method"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"mfa_method": "SMS"})
    assert result["step_id"] == "mfa"
    assert result["description_placeholders"]["mfa_recipient"] == "07xx"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "000000"})
    assert result["errors"] == {"base": "mfa_failed"}
    # Cod bun, dar lista de contracte pică: codul nu trebuie cerut iar
    eon.errors = {"account-contracts/list": 500}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": CODE})
    assert result["errors"] == {"base": "cannot_connect"}
    eon.errors = {}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": CODE})
    assert result["step_id"] == "select_contracts"
    assert eon.count("second-factor-auth/mobile-login") == 2


async def test_login_errors(hass, eon):
    result = await start(hass, "gresita")
    assert result["errors"] == {"base": "auth_failed"}
    eon.login_status = 503
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": USER, "password": PASSWORD, "update_interval": 21600}
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_unreadable_contracts_are_not_an_empty_account(hass, eon):
    eon.errors = {"account-contracts/list": 500}
    result = await start(hass)
    assert result["errors"] == {"base": "cannot_connect"}
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_reauth_with_2fa(hass, eon):
    eon.refresh_status = 400
    entry = await setup(hass, token_data=saved_token(requires_mfa=True))
    eon.mfa = True
    eon.password = "noua"
    flow = reauth_flows(hass)[0]
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"password": "noua"})
    assert result["step_id"] == "mfa"
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"code": CODE})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["password"] == "noua"
    assert entry.data["selected_contracts"] == [GAS]


async def test_options_change_contract(hass, eon):
    entry = await setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"username": USER, "password": PASSWORD, "update_interval": 43200}
    )
    assert result["step_id"] == "select_contracts"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"select_all": False, "selected_contracts": [POWER]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.data["selected_contracts"] == [POWER]
    assert entry.data["update_interval"] == 43200
    assert entry.title == "E·ON"
    assert state(hass, "sold_factura", POWER) == "Da"

    devices = {
        next(iter(device.identifiers))[1]: device
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    }
    assert await async_remove_config_entry_device(hass, entry, devices[GAS])
    assert not await async_remove_config_entry_device(hass, entry, devices[POWER])


# ── Trecerea de la versiunile vechi ──────────


async def test_old_entry(hass, eon):
    """v1: un singur cod, fără tipul contractului; plus senzorul de licență rămas."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        data={"username": USER, "password": PASSWORD, "cod_incasare": POWER},
        options={"update_interval": 30000},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, f"eonromania_licenta_{POWER}", config_entry=entry
    )
    eon.graphic = {}
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.version == 3
    assert entry.data["update_interval"] == 30000
    assert entry.data["contract_metadata"][POWER]["utility_type"] == "01"
    assert state(hass, "index_energie_electrica", POWER) == "5000"
    assert registry.async_get(old.entity_id) is None


async def test_unload(hass, eon):
    entry = await setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_no_personal_data_in_diagnostics_or_log(hass, eon, caplog):
    eon.errors = {"payment-list": 500}
    entry = await setup(hass)
    text = json.dumps(await async_get_config_entry_diagnostics(hass, entry))
    assert '"failed": ["payments"]' in text
    own_log = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith("custom_components.eonromania")
    )
    assert own_log
    for secret in (USER, PASSWORD, GAS, "acces-1", "reinnoire-1", "Exemplului"):
        assert secret not in text
        assert secret not in own_log

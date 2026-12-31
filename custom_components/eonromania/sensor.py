"""Platforma Sensor pentru E·ON România."""

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from . import EonConfigEntry
from .const import ATTRIBUTION, DOMAIN
from .coordinator import EonRomaniaCoordinator
from .helpers import (
    CONVENTION_MONTH_MAPPING,
    INVOICE_BALANCE_KEY_MAP,
    INVOICE_BALANCE_MONEY_KEYS,
    MONTHS_NUM_RO,
    PORTFOLIO_LABEL,
    READING_TYPE_MAP,
    UNIT_NORMALIZE,
    UTILITY_TYPE_LABEL,
    UTILITY_TYPE_SENSOR_LABEL,
    build_address_consum,
    find_device,
    format_invoice_due_message,
    format_number_ro,
    format_ron,
    get_meter_data,
    invoice_amount,
    meter_value,
)

PARALLEL_UPDATES = 0


class EonRomaniaEntity(CoordinatorEntity[EonRomaniaCoordinator], SensorEntity):
    """Clasă de bază pentru entitățile E·ON România."""

    _attr_has_entity_name = False

    def __init__(self, coordinator: EonRomaniaCoordinator, config_entry: EonConfigEntry) -> None:
        """Inițializare cu coordinator și config_entry."""
        super().__init__(coordinator)
        self._cod_incasare = coordinator.cod_incasare
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._cod_incasare)},
            name=f"E·ON România ({self._cod_incasare})",
            manufacturer="E·ON România",
            entry_type=DeviceEntryType.SERVICE,
        )


# ──────────────────────────────────────────────
# Construirea senzorilor
# ──────────────────────────────────────────────
def _meter_sensors(
    coordinator: EonRomaniaCoordinator,
    entry: EonConfigEntry,
    meter_data: dict,
    subcontract: str | None = None,
    utility_type: str | None = None,
) -> list[EonRomaniaEntity]:
    """Index și „Citire permisă” pentru fiecare contor.

    Primul contor păstrează ID-urile fără număr; următoarele îl au în ID.
    """
    devices = (meter_data.get("indexDetails") or {}).get("devices") or []
    numbers = list(dict.fromkeys(d.get("deviceNumber") for d in devices)) or [None]
    return [
        sensor(coordinator, entry, number, subcontract, utility_type, extra=position > 0)
        for position, number in enumerate(numbers)
        for sensor in (CitireIndexSensor, CitirePermisaSensor)
    ]


def _consumption_by_year(data: dict[str, Any]) -> dict[int, dict[int, dict[str, float]]]:
    """Consumul facturat: {an: {lună: valori}}, fără anii goi."""
    graphic = data.get("graphic_consumption")
    years: dict[int, dict[int, dict[str, float]]] = {}
    for item in (graphic.get("consumption") or []) if isinstance(graphic, dict) else []:
        year, month = item.get("year"), item.get("month")
        total, daily = item.get("consumptionValue"), item.get("consumptionValueDayValue")
        if not year or not month or total is None or daily is None:
            continue
        years.setdefault(int(year), {})[int(month)] = {"total": total, "daily": daily}
    return {
        year: months
        for year, months in years.items()
        if any(v["total"] > 0 or v["daily"] > 0 for v in months.values())
    }


def _payment_date(payment: dict) -> datetime | None:
    """Data plății sau None dacă lipsește ori e invalidă."""
    try:
        return datetime.fromisoformat(payment.get("paymentDate") or "")
    except ValueError:
        return None


def _unit(coordinator: EonRomaniaCoordinator) -> str:
    """Unitatea afișată în atribute."""
    unit = coordinator.data["um"]
    return UNIT_NORMALIZE.get(unit, unit)


def _slug(suffix: str) -> str:
    """Numărul contorului, în forma permisă într-un entity_id."""
    return f"_{slugify(suffix)}" if suffix else ""


def _history_years(data: dict[str, Any]) -> list[dict]:
    history = data.get("meter_history")
    return (history.get("history") or []) if isinstance(history, dict) else []


def _recent_years(years: Iterable[int]) -> list[int]:
    """Cel mai recent an cu date și anul dinaintea lui, dacă are și el date."""
    found = set(years)
    return [year for year in sorted(found) if year >= max(found) - 1]


def _build_sensors(
    coordinator: EonRomaniaCoordinator, entry: EonConfigEntry
) -> list[SensorEntity]:
    """Senzorii pentru care avem date acum."""
    data = coordinator.data
    if not data:
        return []
    if coordinator.account_only:
        return [UserDetailsSensor(coordinator, entry)]

    sensors: list[SensorEntity] = [
        ContractDetailsSensor(coordinator, entry),
        FacturaRestantaSensor(coordinator, entry),
        InvoiceBalanceSensor(coordinator, entry),
        ConventieConsumSensor(coordinator, entry),
    ]
    if coordinator.has_prosum:
        sensors.append(FacturaProsumSensor(coordinator, entry))
        sensors.append(InvoiceBalanceProsumSensor(coordinator, entry))
    if coordinator.has_rescheduling:
        sensors.append(ReschedulingPlansSensor(coordinator, entry))
    payment_years = [d.year for p in data.get("payments") or [] if (d := _payment_date(p))]
    sensors += [ArhivaPlatiSensor(coordinator, entry, y) for y in _recent_years(payment_years)]

    if coordinator.is_collective:
        utilities = {
            s.get("accountContract"): s.get("utilityType") for s in data.get("subcontracts") or []
        }
        for code, meter_data in data["subcontracts_meter_index"].items():
            sensors += _meter_sensors(coordinator, entry, meter_data, code, utilities.get(code))
        return sensors

    if isinstance(data.get("meter_index"), dict):
        sensors += _meter_sensors(coordinator, entry, data["meter_index"])
    index_years = [y["year"] for y in _history_years(data) if y.get("year")]
    sensors += [ArhivaSensor(coordinator, entry, y) for y in _recent_years(index_years)]
    sensors += [
        ArhivaComparareConsumAnualGraficSensor(coordinator, entry, y)
        for y in _recent_years(_consumption_by_year(data))
    ]
    return sensors


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EonConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Adaugă senzorii acum și pe cei care apar mai târziu (an nou, prosumator etc.)."""

    def watch(coordinator: EonRomaniaCoordinator) -> Callable[[], None]:
        added: set[str | None] = set()

        @callback
        def add_new() -> None:
            new = [s for s in _build_sensors(coordinator, entry) if s.unique_id not in added]
            added.update(s.unique_id for s in new)
            if new:
                async_add_entities(new)

        add_new()
        return coordinator.async_add_listener(add_new)

    for coordinator in entry.runtime_data.coordinators.values():
        entry.async_on_unload(watch(coordinator))


# ──────────────────────────────────────────────
# UserDetailsSensor (pentru conturi fără contracte)
# ──────────────────────────────────────────────
class UserDetailsSensor(CoordinatorEntity[EonRomaniaCoordinator], SensorEntity):
    """Senzor cu datele personale ale utilizatorului (pentru conturi fără contracte)."""

    _attr_has_entity_name = False
    _attr_icon = "mdi:account-circle"

    def __init__(self, coordinator: EonRomaniaCoordinator, config_entry: EonConfigEntry):
        super().__init__(coordinator)
        self._config_entry = config_entry
        username = config_entry.data.get("username", "unknown")
        safe_username = username.replace("@", "_").replace(".", "_")
        self._attr_name = "Date personale E·ON"
        self._attr_unique_id = f"{DOMAIN}_user_details_{safe_username}"
        self.entity_id = f"sensor.{DOMAIN}_{safe_username}_date_personale"

    @property
    def device_info(self) -> DeviceInfo:
        username = self._config_entry.data.get("username", "unknown")
        return DeviceInfo(
            identifiers={(DOMAIN, f"account_{username}")},
            name=f"E·ON România ({username})",
            manufacturer="E·ON România",
            model="Cont personal",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def native_value(self):
        data = self.coordinator.data
        if not data:
            return None
        user = data.get("user_details")
        if not user or not isinstance(user, dict):
            return None
        first = user.get("firstName", "")
        last = user.get("lastName", "")
        return f"{first} {last}".strip() or user.get("email", "Necunoscut")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        data = self.coordinator.data
        if not data:
            return None
        user = data.get("user_details")
        if not user or not isinstance(user, dict):
            return None

        attrs: dict[str, Any] = {
            "nume": user.get("lastName", ""),
            "prenume": user.get("firstName", ""),
            "email": user.get("email", ""),
            "telefon_mobil": user.get("mobilePhoneNumber", ""),
            "telefon_fix": user.get("fixPhoneNumber", ""),
            "tip_utilizator": user.get("userType", ""),
            "mfa_activ": user.get("secondFactorAuth", False),
            "metoda_mfa": user.get("secondFactorAuthMethod") or "—",
            "alerta_mfa": user.get("mfaAlert", ""),
            "migrat": user.get("migrated", False),
            "gdpr_afisat": user.get("showGDPR", False),
            "wallet_activ": user.get("showWallet", False),
            "contracte": "Niciun contract asociat",
            "attribution": ATTRIBUTION,
        }
        return attrs


# ──────────────────────────────────────────────
# ContractDetailsSensor (înlocuiește DateContractSensor)
# ──────────────────────────────────────────────
class ContractDetailsSensor(EonRomaniaEntity):
    """Senzor pentru afișarea datelor contractului."""

    _attr_icon = "mdi:file-document-edit-outline"

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator, config_entry)
        self._attr_name = "Date contract"
        self._attr_unique_id = f"{DOMAIN}_date_contract_{self._cod_incasare}"
        self.entity_id = f"sensor.{DOMAIN}_{self._cod_incasare}_date_contract"

    @property
    def native_value(self):
        data = self.coordinator.data.get("contract_details")
        if not data:
            return None
        return data.get("accountContract")

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data.get("contract_details")
        if not isinstance(data, dict):
            return {}

        is_collective = self.coordinator.data.get("is_collective", False)

        if is_collective:
            return self._build_collective_attributes(data)
        return self._build_individual_attributes(data)

    def _build_individual_attributes(self, data: dict) -> dict[str, Any]:
        """Construiește atributele pentru un contract individual (gaz sau curent)."""
        attributes: dict[str, Any] = {}

        # ─────────────────────────────
        # Date generale contract
        # ─────────────────────────────
        if data.get("accountContract"):
            attributes["Cod încasare"] = data["accountContract"]

        if data.get("consumptionPointCode"):
            attributes["Cod loc de consum (NLC)"] = data["consumptionPointCode"]

        if data.get("pod"):
            attributes["CLC - Cod punct de măsură"] = data["pod"]

        if data.get("distributorName"):
            attributes["Operator de Distribuție (OD)"] = data["distributorName"]

        # ─────────────────────────────
        # Prețuri
        # ─────────────────────────────
        price_data = data.get("supplierAndDistributionPrice")
        if isinstance(price_data, dict):

            if price_data.get("contractualPrice") is not None:
                attributes["Preț final (fără TVA)"] = f"{price_data['contractualPrice']} lei"

            if price_data.get("contractualPriceWithVat") is not None:
                attributes["Preț final (cu TVA)"] = f"{price_data['contractualPriceWithVat']} lei"

            components = price_data.get("priceComponents")
            if isinstance(components, dict):

                if components.get("supplierPrice") is not None:
                    attributes["Preț furnizare"] = f"{components['supplierPrice']} lei/kWh"

                if components.get("distributionPrice") is not None:
                    attributes["Tarif reglementat distribuție"] = f"{components['distributionPrice']} lei/kWh"

                if components.get("transportPrice") is not None:
                    attributes["Tarif reglementat transport"] = f"{components['transportPrice']} lei/kWh"

            if price_data.get("pcs") is not None:
                attributes["PCS"] = str(price_data["pcs"])

        # ─────────────────────────────
        # Adresă (folosește helperul!)
        # ─────────────────────────────
        address_obj = data.get("consumptionPointAddress")
        if isinstance(address_obj, dict):
            formatted_address = build_address_consum(address_obj)
            if formatted_address:
                attributes["Adresă consum"] = formatted_address

        # ─────────────────────────────
        # Date verificare / revizie
        # ─────────────────────────────
        if data.get("verificationExpirationDate"):
            attributes["Următoarea verificare a instalației"] = data["verificationExpirationDate"]

        if data.get("revisionStartDate"):
            attributes["Data inițierii reviziei"] = data["revisionStartDate"]

        if data.get("revisionExpirationDate"):
            attributes["Următoarea revizie tehnică"] = data["revisionExpirationDate"]

        attributes["attribution"] = ATTRIBUTION

        return attributes

    def _build_collective_attributes(self, data: dict) -> dict[str, Any]:
        """Construiește atributele pentru un contract colectiv/DUO (gaz + curent)."""
        attributes: dict[str, Any] = {}

        # ─────────────────────────────
        # Date contract colectiv (din contract_details)
        # ─────────────────────────────
        if data.get("accountContract"):
            attributes["Cod încasare (DUO)"] = data["accountContract"]

        attributes["Tip contract"] = "Colectiv / DUO (gaz + curent)"

        if data.get("contractName"):
            attributes["Nume contract"] = data["contractName"]

        # Adresă de corespondență (din contractul principal)
        mailing = data.get("mailingAddress")
        if isinstance(mailing, dict):
            formatted = build_address_consum(mailing)
            if formatted:
                attributes["Adresă de corespondență"] = formatted

        # ─────────────────────────────
        # Subcontracte din list-with-subcontracts
        # (acum e o listă plată de sub-contracte, extrasă din subContracts[])
        # ─────────────────────────────
        subcontracts = self.coordinator.data.get("subcontracts")
        subcontracts_details = self.coordinator.data.get("subcontracts_details")

        if subcontracts and isinstance(subcontracts, list):
            attributes["────"] = ""
            attributes["Număr subcontracte"] = len(subcontracts)

            for sub in subcontracts:
                if not isinstance(sub, dict):
                    continue

                sub_ac = sub.get("accountContract", "N/A")
                utility = sub.get("utilityType", "")
                utility_label = UTILITY_TYPE_LABEL.get(utility, utility or "Necunoscut")

                prefix = utility_label
                attributes[f"{prefix} — Cod încasare"] = sub_ac

                if sub.get("consumptionPointCode"):
                    attributes[f"{prefix} — Cod loc consum (NLC)"] = sub["consumptionPointCode"]

                if sub.get("pod"):
                    attributes[f"{prefix} — Cod punct măsură (POD)"] = sub["pod"]

                sub_addr = sub.get("consumptionPointAddress")
                if isinstance(sub_addr, dict):
                    formatted_sub = build_address_consum(sub_addr)
                    if formatted_sub:
                        attributes[f"{prefix} — Adresă consum"] = formatted_sub

        # ─────────────────────────────
        # Detalii subcontracte din contracts-details-list
        # (structură plată: fiecare element are prețuri, citiri contor, date revizie etc.)
        # ─────────────────────────────
        if subcontracts_details and isinstance(subcontracts_details, list):
            for detail in subcontracts_details:
                if not isinstance(detail, dict):
                    continue

                detail_ac = detail.get("accountContract", "N/A")
                # Preferăm portfolioName (GN/EE) dacă e prezent, altfel utilityType
                portfolio = detail.get("portfolioName", "")
                utility = detail.get("utilityType", "")
                if portfolio and portfolio in PORTFOLIO_LABEL:
                    utility_label = PORTFOLIO_LABEL[portfolio]
                elif utility in UTILITY_TYPE_LABEL:
                    utility_label = UTILITY_TYPE_LABEL[utility]
                else:
                    utility_label = portfolio or utility or "Necunoscut"

                prefix = utility_label

                attributes[f"──── {utility_label} ────"] = ""

                attributes[f"{prefix} — Cod încasare"] = detail_ac

                if detail.get("distributorName"):
                    attributes[f"{prefix} — Operator Distribuție (OD)"] = detail["distributorName"]

                if detail.get("contractName"):
                    attributes[f"{prefix} — Nume contract"] = detail["contractName"]

                if detail.get("productName"):
                    attributes[f"{prefix} — Produs"] = detail["productName"]

                if detail.get("consumptionPointCode"):
                    attributes[f"{prefix} — Cod loc consum (NLC)"] = detail["consumptionPointCode"]

                if detail.get("pod"):
                    attributes[f"{prefix} — Cod punct măsură (POD)"] = detail["pod"]

                # Prețuri subcontract
                price_data = detail.get("supplierAndDistributionPrice")
                if isinstance(price_data, dict):
                    if price_data.get("contractualPrice") is not None:
                        attributes[f"{prefix} — Preț final (fără TVA)"] = f"{price_data['contractualPrice']} lei"

                    if price_data.get("contractualPriceWithVat") is not None:
                        attributes[f"{prefix} — Preț final (cu TVA)"] = f"{price_data['contractualPriceWithVat']} lei"

                    components = price_data.get("priceComponents")
                    if isinstance(components, dict):
                        if components.get("supplierPrice") is not None:
                            attributes[f"{prefix} — Preț furnizare"] = f"{components['supplierPrice']} lei"
                        if components.get("distributionPrice") is not None:
                            attributes[f"{prefix} — Tarif distribuție"] = f"{components['distributionPrice']} lei"
                        if components.get("transportPrice") is not None:
                            attributes[f"{prefix} — Tarif transport"] = f"{components['transportPrice']} lei"

                    if price_data.get("pcs") is not None:
                        attributes[f"{prefix} — PCS"] = str(price_data["pcs"])

                # Citiri contor (meterReadings)
                meter_readings = detail.get("meterReadings")
                if isinstance(meter_readings, list) and meter_readings:
                    for mr in meter_readings:
                        if not isinstance(mr, dict):
                            continue
                        meter_num = mr.get("meterNumber", "")
                        if mr.get("currentIndex") is not None:
                            attributes[f"{prefix} — Index actual ({meter_num})"] = format_number_ro(mr["currentIndex"])
                        if mr.get("oldIndex") is not None:
                            attributes[f"{prefix} — Index vechi ({meter_num})"] = format_number_ro(mr["oldIndex"])
                        reading_type = mr.get("readingType", "")
                        if reading_type:
                            attributes[f"{prefix} — Tip citire ({meter_num})"] = READING_TYPE_MAP.get(reading_type, reading_type)

                # Adresă consum subcontract
                sub_addr = detail.get("consumptionPointAddress")
                if isinstance(sub_addr, dict):
                    formatted_sub = build_address_consum(sub_addr)
                    if formatted_sub:
                        attributes[f"{prefix} — Adresă consum"] = formatted_sub

                # Verificare / revizie instalație
                if detail.get("verificationExpirationDate"):
                    attributes[f"{prefix} — Verificare instalație"] = detail["verificationExpirationDate"]

                if detail.get("revisionExpirationDate"):
                    attributes[f"{prefix} — Revizie tehnică"] = detail["revisionExpirationDate"]

                if detail.get("revisionStartDate"):
                    attributes[f"{prefix} — Dată inițiere revizie"] = detail["revisionStartDate"]

        attributes["attribution"] = ATTRIBUTION

        return attributes


# ──────────────────────────────────────────────
# InvoiceBalanceSensor
# ──────────────────────────────────────────────
class InvoiceBalanceSensor(EonRomaniaEntity):
    """Senzor pentru soldul facturii per contract."""

    _attr_icon = "mdi:cash"

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator, config_entry)
        self._attr_name = "Sold factură"
        self._attr_unique_id = f"{DOMAIN}_sold_factura_{self._cod_incasare}"
        self.entity_id = f"sensor.{DOMAIN}_{self._cod_incasare}_sold_factura"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.known("invoice_balance"):
            return None
        data = self.coordinator.data.get("invoice_balance")
        if not isinstance(data, dict):
            return "Nu"
        balance = data.get("balance", data.get("total", data.get("totalBalance")))
        return "Da" if float(balance or 0) > 0 else "Nu"

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data.get("invoice_balance")
        if not data:
            return {"attribution": ATTRIBUTION}

        attributes = {}
        if isinstance(data, dict):
            for key, value in data.items():
                if value is None:
                    continue
                label = INVOICE_BALANCE_KEY_MAP.get(key, key)
                if isinstance(value, (int, float)) and key in INVOICE_BALANCE_MONEY_KEYS:
                    attributes[label] = f"{format_ron(float(value))} lei"
                elif isinstance(value, bool) or (isinstance(value, str) and value.lower() in ("true", "false")):
                    bool_val = value if isinstance(value, bool) else value.lower() == "true"
                    attributes[label] = "Da" if bool_val else "Nu"
                else:
                    attributes[label] = value
        attributes["attribution"] = ATTRIBUTION
        return attributes


# ──────────────────────────────────────────────
# InvoiceBalanceProsumSensor
# ──────────────────────────────────────────────
class InvoiceBalanceProsumSensor(EonRomaniaEntity):
    """Senzor pentru soldul facturii prosumator."""

    _attr_icon = "mdi:solar-power-variant"

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator, config_entry)
        self._attr_name = "Sold prosumator"
        self._attr_unique_id = f"{DOMAIN}_sold_prosumator_{self._cod_incasare}"
        self.entity_id = f"sensor.{DOMAIN}_{self._cod_incasare}_sold_prosumator"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.known("invoice_balance_prosum"):
            return None
        data = self.coordinator.data.get("invoice_balance_prosum")
        balance = data.get("balance") if isinstance(data, dict) else 0
        return "Da" if float(balance or 0) > 0 else "Nu"

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data.get("invoice_balance_prosum")
        if not data or not isinstance(data, dict):
            return {"attribution": ATTRIBUTION}
        attributes = {}
        balance = float(data.get("balance") or 0)
        if balance > 0:
            attributes["Sold"] = f"{format_ron(balance)} lei (datorie)"
        elif balance < 0:
            attributes["Sold"] = f"{format_ron(abs(balance))} lei (credit)"
        else:
            attributes["Sold"] = "0,00 lei"
        if data.get("refund"):
            attributes["Rambursare disponibilă"] = "Da"
        if data.get("refundInProcess"):
            attributes["Rambursare în proces"] = "Da"
        if data.get("date"):
            attributes["Data sold"] = data.get("date")
        attributes["attribution"] = ATTRIBUTION
        return attributes


# ──────────────────────────────────────────────
# ReschedulingPlansSensor
# ──────────────────────────────────────────────
class ReschedulingPlansSensor(EonRomaniaEntity):
    """Senzor pentru planurile de eșalonare."""

    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator, config_entry)
        self._attr_name = "Planuri eșalonare"
        self._attr_unique_id = f"{DOMAIN}_rescheduling_plans_{self._cod_incasare}"
        self.entity_id = f"sensor.{DOMAIN}_{self._cod_incasare}_rescheduling_plans"

    @property
    def native_value(self):
        data = self.coordinator.data.get("rescheduling_plans")
        if not data or not isinstance(data, list):
            return 0
        return len(data)

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data.get("rescheduling_plans")
        if not data or not isinstance(data, list):
            return {"attribution": ATTRIBUTION}
        attributes = {}
        for idx, plan in enumerate(data, start=1):
            attributes[f"Plan {idx}"] = str(plan)
        attributes["attribution"] = ATTRIBUTION
        return attributes


# ──────────────────────────────────────────────
# CitireIndexSensor
# ──────────────────────────────────────────────
class _MeterSensor(EonRomaniaEntity):
    """Senzor legat de un contor (al contractului sau al unui subcontract DUO)."""

    def __init__(
        self,
        coordinator: EonRomaniaCoordinator,
        config_entry: EonConfigEntry,
        device_number: str | None,
        subcontract_code: str | None = None,
        utility_type: str | None = None,
        *,
        extra: bool = False,
    ) -> None:
        super().__init__(coordinator, config_entry)
        self._device_number = device_number
        self._subcontract_code = subcontract_code
        self._code = subcontract_code or self._cod_incasare
        self._utility_type = utility_type
        # Doar al doilea contor și următoarele au numărul în ID
        self._suffix = f"_{device_number}" if extra else ""

    @property
    def _meter_data(self) -> dict | None:
        return get_meter_data(
            self.coordinator.data, self._code, is_subcontract=self._subcontract_code is not None
        )

    @property
    def _device(self) -> dict | None:
        return find_device(self._meter_data, self._device_number)

    @property
    def _reading_period(self) -> dict:
        return (self._meter_data or {}).get("readingPeriod") or {}


# ──────────────────────────────────────────────
# CitireIndexSensor
# ──────────────────────────────────────────────
class CitireIndexSensor(_MeterSensor):
    """Indexul contorului; poate fi folosit în panoul Energie."""

    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        utility = self._utility_type
        if utility not in UTILITY_TYPE_SENSOR_LABEL:
            utility = "02" if self.coordinator.data["um"].startswith("m") else "01"
        _, name, icon, key = UTILITY_TYPE_SENSOR_LABEL[utility]
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{DOMAIN}_index_curent_{self._code}{self._suffix}"
        self.entity_id = f"sensor.{DOMAIN}_{self._code}_{key}{_slug(self._suffix)}"
        if utility == "02":
            self._attr_device_class = SensorDeviceClass.GAS
            self._attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
        else:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    @property
    def native_value(self) -> int | None:
        return meter_value(self._device)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        device = self._device
        if device is None:
            return {"În curs de actualizare": ""} if self._meter_data else {}
        first_index = (device.get("indexes") or [{}])[0]
        reading_period = self._reading_period
        attributes: dict[str, Any] = {}

        def add(label: str, value: Any) -> None:
            if value is not None:
                attributes[label] = ("Da" if value else "Nu") if isinstance(value, bool) else value

        add("Numărul dispozitivului", device.get("deviceNumber"))
        add("Numărul ID intern citire contor", first_index.get("ablbelnr"))
        add("Data de începere a următoarei citiri", reading_period.get("startDate"))
        add("Data de final a citirii", reading_period.get("endDate"))
        add("Autorizat să citească contorul", reading_period.get("allowedReading"))
        add("Permite modificarea citirii", reading_period.get("allowChange"))
        add("Dispozitiv inteligent", reading_period.get("smartDevice"))
        if (reading_type := reading_period.get("currentReadingType")) is not None:
            labels = {"01": "Citire distribuitor", "02": "Autocitire", "03": "Estimare"}
            attributes["Tipul citirii curente"] = labels.get(reading_type, "Necunoscut")
        add("Citire anterioară", first_index.get("minValue"))
        add("Ultima citire validată", first_index.get("oldValue"))
        add("Index propus pentru facturare", first_index.get("currentValue"))
        add("Trimis la", first_index.get("sentAt"))
        add("Poate fi modificat până la", first_index.get("canBeChangedTill"))
        attributes["attribution"] = ATTRIBUTION
        return attributes


# ──────────────────────────────────────────────
# CitirePermisaSensor
# ──────────────────────────────────────────────
class CitirePermisaSensor(_MeterSensor):
    """Spune dacă indexul poate fi transmis acum."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        label = {"01": " electricitate", "02": " gaz"}.get(self._utility_type or "", "")
        self._attr_name = f"Citire permisă{label}"
        self._attr_unique_id = f"{DOMAIN}_citire_permisa_{self._code}{self._suffix}"
        self.entity_id = f"sensor.{DOMAIN}_{self._code}_citire_permisa{_slug(self._suffix)}"

    @property
    def native_value(self) -> str | None:
        if self._meter_data is None:
            return None
        period = self._reading_period
        # E·ON spune direct dacă suntem în perioadă; altfel comparăm datele
        for key in ("inPeriod", "allowedReading"):
            if period.get(key) is not None:
                return "Da" if period[key] else "Nu"
        start = dt_util.parse_date((period.get("startDate") or "")[:10])
        end = dt_util.parse_date((period.get("endDate") or "")[:10])
        today = dt_util.now().date()
        return "Da" if start and start <= today and (end is None or today <= end) else "Nu"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        device = self._device
        if device is None:
            return {"În curs de actualizare": ""} if self._meter_data else {}
        index = (device.get("indexes") or [{}])[0]
        period = self._reading_period
        start, end = period.get("startDate"), period.get("endDate")
        attributes: dict[str, Any] = {
            "ID intern citire contor (SAP)": index.get("ablbelnr") or "Necunoscut",
            "Indexul poate fi trimis până la": (
                f"{end} 23:59:59" if end else "Perioada nu a fost stabilită"
            ),
        }
        if index.get("canBeChangedTill"):
            attributes["Indexul poate fi modificat până la"] = index["canBeChangedTill"]
        if start and end:
            attributes["Perioadă transmitere index"] = f"{start} — {end}"
        if period.get("inPeriod") is not None:
            attributes["În perioadă de citire"] = "Da" if period["inPeriod"] else "Nu"
        if period.get("allowedReading") is not None:
            attributes["Citire autorizată"] = "Da" if period["allowedReading"] else "Nu"
        attributes["Cod încasare"] = self._code
        return attributes

    @property
    def icon(self) -> str:
        return {
            "Da": "mdi:clock-check-outline",
            "Nu": "mdi:clock-alert-outline",
        }.get(self.native_value or "", "mdi:cog-stop-outline")


# ──────────────────────────────────────────────
# FacturaRestantaSensor
# ──────────────────────────────────────────────
class FacturaRestantaSensor(EonRomaniaEntity):
    """Senzor pentru afișarea soldului restant al facturilor."""

    _attr_icon = "mdi:invoice-text-arrow-left"

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator, config_entry)
        self._attr_name = "Factură restantă"
        self._attr_unique_id = f"{DOMAIN}_factura_restanta_{self._cod_incasare}"
        self.entity_id = f"sensor.{DOMAIN}_{self._cod_incasare}_factura_restanta"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.known("invoices_unpaid"):
            return None
        invoices = self.coordinator.data.get("invoices_unpaid") or []
        return "Da" if any(invoice_amount(i) > 0 for i in invoices) else "Nu"

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data.get("invoices_unpaid")
        if not self.coordinator.known("invoices_unpaid"):
            return {"attribution": ATTRIBUTION}
        if not data or not isinstance(data, list):
            return {
                "Total neachitat": "0,00 lei",
                "Detalii": "Nu există facturi disponibile",
                "attribution": ATTRIBUTION,
            }

        attributes = {}
        total_sold = 0.0

        for idx, item in enumerate(data, start=1):
            display_value = invoice_amount(item)

            if display_value > 0:
                total_sold += display_value
                raw_date = item.get("maturityDate") or "Necunoscut"
                try:
                    msg = format_invoice_due_message(display_value, raw_date)
                    attributes[f"Factură {idx}"] = msg
                except ValueError:
                    attributes[f"Factură {idx}"] = f"{format_ron(display_value)} lei"

        attributes["Total neachitat"] = f"{format_ron(total_sold)} lei" if total_sold > 0 else "0,00 lei"
        attributes["attribution"] = ATTRIBUTION
        return attributes


# ──────────────────────────────────────────────
# FacturaProsumSensor
# ──────────────────────────────────────────────
class FacturaProsumSensor(EonRomaniaEntity):
    """Senzor pentru afișarea soldului restant al facturilor de prosumator."""

    _attr_icon = "mdi:invoice-text-arrow-left"

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator, config_entry)
        self._attr_name = "Factură restantă prosumator"
        self._attr_unique_id = f"{DOMAIN}_factura_prosumator_{self._cod_incasare}"
        self.entity_id = f"sensor.{DOMAIN}_{self._cod_incasare}_factura_prosumator"

    @property
    def native_value(self) -> str:
        if invoices := self.coordinator.data.get("invoices_prosum"):
            return "Da" if any(invoice_amount(i) > 0 for i in invoices) else "Nu"
        balance = self.coordinator.data.get("invoice_balance_prosum")
        amount = balance.get("balance") if isinstance(balance, dict) else 0
        return "Da" if float(amount or 0) > 0 else "Nu"

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data.get("invoices_prosum")
        if not data or not isinstance(data, list):
            return {
                "Total neachitat": "0,00 lei",
                "Detalii": "Nu există facturi disponibile",
                "attribution": ATTRIBUTION,
            }

        attributes = {}
        total_sold = 0.0
        total_credit = 0.0

        for idx, item in enumerate(data, start=1):
            display_value = invoice_amount(item)
            raw_date = item.get("maturityDate") or "Necunoscut"
            invoice_number = item.get("invoiceNumber", "N/A")
            invoice_type = item.get("type") or "factură"

            try:
                if display_value > 0:
                    total_sold += display_value
                    msg = format_invoice_due_message(display_value, raw_date)
                    attributes[f"Factură {idx} ({invoice_number})"] = msg
                elif display_value < 0:
                    total_credit += abs(display_value)
                    msg = f"Credit de {format_ron(abs(display_value))} lei pentru {invoice_type.lower()} (scadentă {raw_date})"
                    attributes[f"Credit {idx} ({invoice_number})"] = msg
                else:
                    attributes[f"Factură {idx} ({invoice_number})"] = f"Fără sold (scadentă {raw_date})"
            except ValueError:
                if display_value > 0:
                    attributes[f"Factură {idx} ({invoice_number})"] = f"Datorie de {format_ron(display_value)} lei"
                elif display_value < 0:
                    attributes[f"Credit {idx} ({invoice_number})"] = f"Credit de {format_ron(abs(display_value))} lei"

        if total_sold > 0:
            attributes["Total datorie"] = f"{format_ron(total_sold)} lei"
        if total_credit > 0:
            attributes["Total credit"] = f"{format_ron(total_credit)} lei"
        attributes["Total neachitat"] = f"{format_ron(total_sold)} lei" if total_sold > 0 else "0,00 lei"
        attributes["attribution"] = ATTRIBUTION
        return attributes


# ──────────────────────────────────────────────
# ConventieConsumSensor
# ──────────────────────────────────────────────
class ConventieConsumSensor(EonRomaniaEntity):
    """Senzor pentru afișarea datelor de convenție."""

    _attr_icon = "mdi:chart-bar"

    def __init__(self, coordinator, config_entry):
        super().__init__(coordinator, config_entry)
        self._attr_name = "Convenție consum"
        self._attr_unique_id = f"{DOMAIN}_conventie_consum_{self._cod_incasare}"
        self.entity_id = f"sensor.{DOMAIN}_{self._cod_incasare}_conventie_consum"

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data
        if self.coordinator.is_collective:
            conventions = list(data["subcontracts_conventions"].values())
            if not conventions:
                return None if self.coordinator.failed else "Nu"
        elif self.coordinator.known("consumption_convention"):
            conventions = [data.get("consumption_convention")]
        else:
            return None
        return "Da" if any(self._has_values(c) for c in conventions) else "Nu"

    @staticmethod
    def _has_values(convention: Any) -> bool:
        if not convention or not isinstance(convention, list):
            return False
        line = convention[0].get("conventionLine") or {}
        return any((line.get(key) or 0) > 0 for key in CONVENTION_MONTH_MAPPING)

    @property
    def extra_state_attributes(self):
        is_collective = self.coordinator.data.get("is_collective", False)

        if is_collective:
            return self._attributes_collective()
        return self._attributes_individual()

    def _attributes_individual(self):
        data = self.coordinator.data.get("consumption_convention")
        if not data or not isinstance(data, list) or len(data) == 0:
            return {}
        convention_line = data[0].get("conventionLine", {})
        um = self.coordinator.data.get("um", "m3")
        is_gaz = um.lower().startswith("m")
        unit = "m³" if is_gaz else "kWh"
        attributes = {
            f"Convenție din luna {month}": f"{convention_line.get(key, 0)} {unit}"
            for key, month in CONVENTION_MONTH_MAPPING.items()
        }
        attributes["attribution"] = ATTRIBUTION
        return attributes

    def _attributes_collective(self):
        """Construiește atributele pentru contracte colective/DUO — convenții per subcontract."""
        conventions = self.coordinator.data.get("subcontracts_conventions")
        subcontracts = self.coordinator.data.get("subcontracts")
        if not conventions or not isinstance(conventions, dict):
            return {}

        attributes: dict[str, Any] = {}

        for sc_code, conv_data in conventions.items():
            if not isinstance(conv_data, list) or not conv_data:
                continue

            conv = conv_data[0]
            convention_line = conv.get("conventionLine", {})

            # Detectăm tipul utilității din subcontracte
            utility_label = sc_code
            if subcontracts and isinstance(subcontracts, list):
                for s in subcontracts:
                    if isinstance(s, dict) and s.get("accountContract") == sc_code:
                        ut = s.get("utilityType", "")
                        utility_label = UTILITY_TYPE_LABEL.get(ut, sc_code)
                        break

            # Detectăm unitatea de măsură din convenție (normalizată)
            um_raw = conv.get("unitMeasure", "")
            unit = UNIT_NORMALIZE.get(um_raw, um_raw) if um_raw else "m³"

            attributes[f"──── {utility_label} ────"] = ""

            for key, month in CONVENTION_MONTH_MAPPING.items():
                value = convention_line.get(key, 0)
                attributes[f"{utility_label} — {month}"] = f"{value} {unit}"

            # Date suplimentare convenție
            if conv.get("fromDate"):
                attributes[f"{utility_label} — Valabilă din"] = conv["fromDate"]

            if conv.get("validUntil"):
                attributes[f"{utility_label} — Valabilă până"] = conv["validUntil"]

            price_data = conv.get("accountContractPrice")
            if isinstance(price_data, dict):
                if price_data.get("contractualPrice") is not None:
                    attributes[f"{utility_label} — Preț contractual"] = f"{price_data['contractualPrice']} lei"
                if price_data.get("pcs") is not None:
                    attributes[f"{utility_label} — PCS"] = str(price_data["pcs"])

        attributes["attribution"] = ATTRIBUTION
        return attributes


# ──────────────────────────────────────────────
# ArhivaSensor
# ──────────────────────────────────────────────
class ArhivaSensor(EonRomaniaEntity):
    """Senzor pentru afișarea datelor istorice ale consumului."""

    def __init__(self, coordinator, config_entry, year):
        super().__init__(coordinator, config_entry)
        self.year = year
        um = coordinator.data.get("um", "m3")
        is_gaz = um.lower().startswith("m")
        self._attr_name = f"{year} → Arhivă index gaz" if is_gaz else f"{year} → Arhivă index energie electrică"
        self._attr_icon = "mdi:clipboard-text-clock" if is_gaz else "mdi:clipboard-text-clock-outline"
        self._attr_unique_id = f"{DOMAIN}_arhiva_index_{self._cod_incasare}_{year}"
        self.entity_id = (
            f"sensor.{DOMAIN}_{self._cod_incasare}_arhiva_index_gaz_{year}"
            if is_gaz
            else f"sensor.{DOMAIN}_{self._cod_incasare}_arhiva_index_energie_electrica_{year}"
        )

    @property
    def native_value(self) -> int | None:
        year = self._year_data()
        return None if year is None else len(self._readings(year))

    def _year_data(self) -> dict | None:
        return next(
            (y for y in _history_years(self.coordinator.data) if y.get("year") == self.year), None
        )

    @staticmethod
    def _readings(year: dict) -> list[dict]:
        return [
            reading
            for meter in year.get("meters") or []
            for index in meter.get("indexes") or []
            for reading in index.get("readings") or []
        ]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        year = self._year_data()
        if year is None:
            return {}
        unit = _unit(self.coordinator)
        attributes: dict[str, Any] = {}
        for reading in sorted(self._readings(year), key=lambda r: int(r.get("month") or 0)):
            month = MONTHS_NUM_RO.get(int(reading.get("month") or 0), "necunoscut")
            kind = READING_TYPE_MAP.get(reading.get("readingType"), "necunoscut")
            value = int(float(reading.get("value") or 0))
            attributes[f"Index ({kind}) {month}"] = f"{value} {unit}"
        attributes["attribution"] = ATTRIBUTION
        return attributes


# ──────────────────────────────────────────────
# ArhivaPlatiSensor
# ──────────────────────────────────────────────
class ArhivaPlatiSensor(EonRomaniaEntity):
    """Senzor pentru afișarea istoricului plăților (grupat pe ani)."""

    _attr_icon = "mdi:cash-register"

    def __init__(self, coordinator, config_entry, year):
        super().__init__(coordinator, config_entry)
        self.year = year
        self._attr_name = f"{year} → Arhivă plăți"
        self._attr_unique_id = f"{DOMAIN}_arhiva_plati_{self._cod_incasare}_{year}"
        self.entity_id = f"sensor.{DOMAIN}_{self._cod_incasare}_arhiva_plati_{year}"

    @property
    def native_value(self) -> int:
        return len(self._payments())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        payments = self._payments()
        attributes: dict[str, Any] = {
            f"Plată {index} factură luna {MONTHS_NUM_RO[date.month]}": f"{format_ron(value)} lei"
            for index, (date, value) in enumerate(payments, start=1)
        }
        attributes["Plăți efectuate"] = len(payments)
        attributes["Sumă totală"] = f"{format_ron(sum(value for _, value in payments))} lei"
        attributes["attribution"] = ATTRIBUTION
        return attributes

    def _payments(self) -> list[tuple[datetime, float]]:
        """Plățile anului, în ordine cronologică."""
        found = [
            (date, float(payment.get("value") or 0))
            for payment in self.coordinator.data.get("payments") or []
            if (date := _payment_date(payment)) and date.year == self.year
        ]
        return sorted(found, key=lambda item: item[0].replace(tzinfo=None))



# ──────────────────────────────────────────────
# ArhivaComparareConsumAnualGraficSensor
# ──────────────────────────────────────────────
class ArhivaComparareConsumAnualGraficSensor(EonRomaniaEntity):
    """Senzor pentru afișarea datelor istorice ale consumului."""

    def __init__(self, coordinator, config_entry, year):
        super().__init__(coordinator, config_entry)
        self._year = year
        um = coordinator.data.get("um", "m3")
        is_gaz = um.lower().startswith("m")
        self._attr_name = f"{year} → Arhivă consum gaz" if is_gaz else f"{year} → Arhivă consum energie electrică"
        self._attr_icon = "mdi:chart-bar" if is_gaz else "mdi:lightning-bolt"
        self._attr_unique_id = f"{DOMAIN}_arhiva_consum_{self._cod_incasare}_{year}"
        self.entity_id = (
            f"sensor.{DOMAIN}_{self._cod_incasare}_arhiva_consum_gaz_{year}"
            if is_gaz
            else f"sensor.{DOMAIN}_{self._cod_incasare}_arhiva_consum_energie_electrica_{year}"
        )

    @property
    def _months(self) -> dict[int, dict[str, float]]:
        months = _consumption_by_year(self.coordinator.data).get(self._year) or {}
        return dict(sorted(months.items()))

    @property
    def native_value(self) -> float | None:
        months = self._months
        return round(sum(v["total"] for v in months.values()), 2) if months else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        unit = _unit(self.coordinator)
        months = self._months
        attributes: dict[str, Any] = {"attribution": ATTRIBUTION}
        for month, value in months.items():
            attributes[f"Consum lunar {MONTHS_NUM_RO[month]}"] = (
                f"{format_number_ro(value['total'])} {unit}"
            )
        attributes["────"] = ""
        for month, value in months.items():
            attributes[f"Consum mediu zilnic în {MONTHS_NUM_RO[month]}"] = (
                f"{format_number_ro(value['daily'])} {unit}"
            )
        return attributes

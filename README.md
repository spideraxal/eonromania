# E·ON România — integrare Home Assistant

Contractele, soldul, facturile, plățile, indexul și consumul din contul E·ON Myline, direct în Home Assistant. Funcționează cu gaz, electricitate și contracte DUO, inclusiv pentru conturile cu verificare în doi pași (2FA).

Proiectul pornește de la [cnecrea/eonromania](https://github.com/cnecrea/eonromania) 4.1.4, scris de cnecrea și publicat sub licența MIT. Nu cere cheie de licență și comunică numai cu serverele E·ON. Nu este un produs oficial E·ON.

## Instalare

Prin HACS:

1. HACS → ⋮ → **Custom repositories**
2. Adaugă `https://github.com/spideraxal/eonromania`, categoria **Integration**
3. Instalează „E·ON România” și repornește Home Assistant

Manual: copiază `custom_components/eonromania` în `config/custom_components` și repornește.

Este necesar Home Assistant 2026.1 sau mai nou.

## Configurare

**Setări → Dispozitive și servicii → Adaugă integrare → E·ON România.** Introdu emailul și parola din Myline, codul 2FA dacă E·ON îl cere, apoi alege contractele. Fiecare contract apare cu adresa lui.

Contul, intervalul (minimum 6 ore) și contractele se schimbă din **Configurare**. Dacă parola se schimbă sau sesiunea expiră, Home Assistant cere reautentificarea.

### Dacă ai folosit varianta originală

Domeniul și ID-urile entităților sunt cele din 4.1.4. În HACS, șterge depozitul vechi, adaugă-l pe acesta, instalează și repornește. Nu șterge integrarea din **Dispozitive și servicii**, ca să păstrezi contul configurat. Dacă Home Assistant spune că intrarea nu poate fi migrată, șterge-o și adaugă contul din nou.

## Entități

`{cod}` este codul de încasare. Arhivele există pentru ultimii doi ani (`{an}`) cu date la E·ON.

| Entitate | Valoare |
| --- | --- |
| `sensor.eonromania_{cod}_sold_factura` | Da / Nu; suma în atributul `Sold` |
| `sensor.eonromania_{cod}_factura_restanta` | Da / Nu; facturile și scadențele în atribute |
| `sensor.eonromania_{cod}_index_gaz` sau `_index_energie_electrica` | Indexul contorului; se poate adăuga în panoul Energie |
| `sensor.eonromania_{cod}_citire_permisa` | Da / Nu; perioada de transmitere în atribute |
| `sensor.eonromania_{cod}_conventie_consum` | Da / Nu; valorile lunare în atribute |
| `sensor.eonromania_{cod}_date_contract` | Codul de încasare; prețuri, adresă, revizii în atribute |
| `sensor.eonromania_{cod}_arhiva_plati_{an}` | Numărul de plăți; sumele în atribute |
| `sensor.eonromania_{cod}_arhiva_index_gaz_{an}` | Numărul de citiri; indexurile în atribute |
| `sensor.eonromania_{cod}_arhiva_consum_gaz_{an}` | Consumul anului; lunile în atribute |
| `sensor.eonromania_{cod}_sold_prosumator`, `_factura_prosumator` | Doar pentru prosumatori |
| `sensor.eonromania_{cod}_rescheduling_plans` | Doar dacă există eșalonări |
| `button.eonromania_{cod}_trimite_index_gaz` sau `_trimite_index_energie_electrica` | Trimite indexul |

La electricitate, arhivele au `energie_electrica` în loc de `gaz`. La contractele DUO, indexul, citirea permisă și butoanele folosesc codul fiecărui subcontract, iar arhivele de index și consum nu sunt disponibile.

O valoare `necunoscut` înseamnă că E·ON nu a răspuns la acea cerere, nu că soldul este zero.

### Trimiterea indexului

Butonul trimite valoarea din `input_number.gas_meter_reading` (gaz) sau `input_number.energy_meter_reading` (electricitate). Creează-le din **Setări → Dispozitive și servicii → Elemente ajutătoare**, cu un maxim potrivit contorului tău. Un index mai mic decât ultimul validat nu este trimis.

### Exemplu: notificare când există sold

```yaml
triggers:
  - trigger: state
    entity_id: sensor.eonromania_009000000001_sold_factura
    to: "Da"
    not_from:
      - unavailable
      - unknown
actions:
  - action: notify.notify
    data:
      message: >
        Factură E·ON: {{ state_attr('sensor.eonromania_009000000001_sold_factura', 'Sold') }}
```

## Probleme

Pornește jurnalul de depanare din pagina integrării și descarcă diagnosticul. Nu conțin emailul, parola sau adresa; din codul de contract apar cel mult ultimele 4 cifre. [Deschide un issue](https://github.com/spideraxal/eonromania/issues) cu ele.

## Dezvoltare

```
pip install -r requirements_test.txt
python -m pytest
```

## Licență

[MIT](LICENSE). Codul original: © 2026 cnecrea.

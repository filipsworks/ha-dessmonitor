# Sandi Solar → ESP32 → MQTT (lokalnie, bez chmury)

Szkic Arduino dla ESP32. Czyta falownik Sandi/Anenji przez port RJ45 (Modbus RTU,
9600 8N1, adres 1) i wystawia go do Home Assistant przez MQTT z autodiscovery.
Obsługuje odczyt telemetrii i zapis ustawień (priorytety, napięcia, prądy, SOC, Eq).

Dotyczy falowników z mapą „Modbus_RTU Communication Description, Version 1.0,
November 2024” (numer protokołu 3–6 w rejestrze 184). Ta sama rodzina w DessMonitor
ma devcode 6544: OP1/OP2, PV1/PV2, priorytety SUB/SBU/SUF i SOF/SNU/OSO/SOR.
Starsze SMG-II (bateria w rejestrze 215, ustawienia od 300) to inna mapa. Szkic
sprawdza rejestr 184 przy starcie. Przy innej wartości nic nie publikuje i nic nie zapisuje.

## Sprzęt

- ESP32 (np. ESP32 DevKit / WROOM-32), zasilanie z USB 5 V.
- Konwerter TTL zależnie od portu falownika:
  - port **RS232**: moduł MAX3232 (zasilany 3,3 V z ESP32),
  - port **RS485**: moduł RS485-TTL 3,3 V z automatycznym kierunkiem (np. XY-485)
    albo MAX485/SP3485 z pinami DE/RE.
- Kabel z wtyczką RJ45 (zarobiony samodzielnie, bez przelotki 1:1 do innych urządzeń).

Port RJ45 obsługuje jednego mastera. Jeśli siedzi w nim teraz dongle Wi-Fi
DessMonitor/EyeBond, wyjmij go. Chmura DessMonitor przestanie wtedy dostawać dane.

## Okablowanie

ESP32 ↔ moduł TTL (piny zmienisz w `config.h`):

| ESP32 | MAX3232 (RS232) | RS485 |
| :--- | :--- | :--- |
| 3V3 | VCC | VCC |
| GND | GND | GND |
| GPIO17 (TX) | TXD / DIN | DI (TXD) |
| GPIO16 (RX) | RXD / ROUT | RO (RXD) |
| `RS485_DE_PIN` | — | DE + RE zwarte razem (tylko moduł bez auto-kierunku) |

Opisy TXD/RXD na modułach bywają odwrócone. Brak odpowiedzi falownika przy dobrym
okablowaniu RJ45? Zamień GPIO16 i GPIO17 w `config.h`.

Moduł ↔ RJ45 falownika:

- **RS232**: TX falownika → wejście RS232 modułu (R1IN), RX falownika ← wyjście
  modułu (T1OUT), GND ↔ GND. Częsty układ (jak w Voltronic): pin 1 = TX falownika,
  pin 2 = RX falownika, pin 8 = GND.
- **RS485**: A ↔ A, B ↔ B, GND ↔ GND.

Zanim podłączysz moduł, sprawdź piny miernikiem względem GND. Na RS232 nadajnik
falownika w spoczynku ma około −5…−12 V. Linie RS485 w spoczynku mają kilka woltów
różnicy A–B. Jeśli któryś pin ma stałe +5 V lub +12 V (zasilanie dongla), nie łącz
go z niczym. Pinout potwierdź w instrukcji swojego modelu: rozkład pinów różni się
między modelami.

## Wgranie

1. Skopiuj `config.example.h` do `config.h` i uzupełnij Wi-Fi, MQTT i piny.
   `config.h` jest w `.gitignore`.
2. Arduino IDE: płytka „ESP32 Dev Module”, biblioteka **PubSubClient** (Nick O'Leary).
   Albo z terminala:

```bash
arduino-cli lib install PubSubClient
```

```bash
arduino-cli compile --fqbn esp32:esp32:esp32 tools/arduino/sandi_modbus_mqtt
```

```bash
arduino-cli upload -p /dev/cu.usbserial-XXXX --fqbn esp32:esp32:esp32 tools/arduino/sandi_modbus_mqtt
```

3. Monitor portu 115200 powinien pokazać `inverter protocol 4, serial ...`.

## Home Assistant

Potrzebny broker MQTT (np. dodatek Mosquitto) i integracja MQTT. Urządzenie
„Sandi Solar” pojawi się samo. Encje dostają identyfikatory w stylu
`sensor.sandi_solar_battery_voltage`, `select.sandi_solar_output_priority`,
`select.sandi_solar_charger_priority`, `number.sandi_solar_float_voltage`.
Opcje selectów to te same skróty co w DessMonitor (SUB/SBU/SUF, SOF/SNU/OSO/SOR).
Automatyzacje wymagają tylko podmiany identyfikatorów encji.

Tematy MQTT:

| Temat | Treść |
| :--- | :--- |
| `sandi/state` | JSON ze wszystkimi wartościami, co 5 s |
| `sandi/status` | `online` / `offline` (offline po 3 nieudanych odczytach) |
| `sandi/set/<klucz>` | zapis: wartość liczbowa, etykieta opcji albo `PRESS` |

Ręczny test zapisu:

```bash
mosquitto_pub -h 192.168.1.10 -u mqtt-user -P mqtt-password -t sandi/set/float_voltage -m 54
```

Zapis przechodzi tylko dla kluczy z `sandi_map.h` i tylko w ich zakresie. Zakresy
pochodzą z instrukcji ANJ-HHS (te same co w `devcode_6544.py`). Zapis tej samej
wartości jest pomijany, żeby nie zużywać EEPROM falownika. Po każdym zapisie szkic
czyta ustawienie z powrotem. Falownik sam odrzuca wartości sprzeczne z innymi
ustawieniami (np. float wyższy niż bulk). Wtedy w logu pojawia się `exception 3`.

Celowo tylko do odczytu: typ baterii, napięcie wyjściowe i częstotliwość,
zabezpieczenie nadnapięciowe baterii, zdalne wyłączenie. Pominięte: kasowanie
licznika energii i reset ustawień.

## Test bez sprzętu

```bash
cd tools/arduino/sandi_modbus_mqtt && c++ -std=c++17 -Wall -Wextra -o test/host_test test/host_test.cpp && ./test/host_test
```

Sprawdza ramki Modbus na przykładach z dokumentacji protokołu, spójność mapy
rejestrów i walidację komend.

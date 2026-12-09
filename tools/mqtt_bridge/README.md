# Sandi Solar → wbudowany datalogger → MQTT (lokalnie, bez chmury)

Mostek w Pythonie dla falowników Sandi/Anenji z wbudowanym dataloggerem Wi-Fi
(EyeBond, DessMonitor). Datalogger nie ma opcji MQTT ani panelu WWW, ale przyjmuje
lokalne polecenie `set>server=IP:PORT;` na UDP 58899. Wtedy łączy się z tym
komputerem na TCP 8899 i tuneluje Modbus RTU do falownika. Mostek trzyma tę sesję,
czyta falownik i publikuje wszystko do Home Assistant przez MQTT z autodiscovery.

Bez dodatkowego sprzętu. Wersja z ESP32 na porcie RJ45 jest w
`tools/arduino/sandi_modbus_mqtt`.

Korzysta z kodu integracji (`custom_components/dessmonitor/local`: serwer
kolektora i odczyt Modbus) oraz z mapy rejestrów szkicu ESP32
(`tools/arduino/sandi_modbus_mqtt/sandi_map.h`). Dlatego uruchamiaj go z całego
repozytorium, nie z samego folderu.

Dotyczy mapy „Modbus_RTU Communication Description, Version 1.0, November 2024”
(protokół 3–6 w rejestrze 184, DessMonitor devcode 6544). Mostek sprawdza rejestr
184 po połączeniu. Przy innej wartości nic nie publikuje.

**Tylko odczyt.** Ustawienia (priorytety, napięcia, prądy, SOC) są widoczne jako
sensory diagnostyczne, ale nie da się ich zmieniać. Lokalny kod integracji celowo
nie ma zapisu Modbus.

## Wymagania

- Python 3.11 lub nowszy (Apple `/usr/bin/python3` to 3.9, nie wystarczy).
- Komputer w tej samej sieci co datalogger. Musi przyjmować przychodzące TCP 8899
  od dataloggera. Zapora macOS może zapytać o zgodę przy pierwszym starcie.
- Broker MQTT, z którego korzysta Home Assistant.

Nie sprawdzono, czy datalogger wysyła dane do DessMonitor, gdy mostek trzyma
połączenie, ani jak szybko wraca do chmury po zatrzymaniu mostka.

## Uruchomienie

```bash
cd tools/mqtt_bridge
```

```bash
cp .env.example .env
```

Uzupełnij w `.env` co najmniej `COLLECTOR_IP` i `MQTT_HOST` (plus login do
brokera). `.env` jest w `.gitignore`. Potem:

```bash
./run.sh
```

Pierwsze uruchomienie tworzy `.venv` i instaluje `paho-mqtt`. W logu powinno być
`Collector connected (reported device code 258)` i `Inverter protocol 4, serial ...`.
`run.sh` restartuje mostek 10 s po każdym wyjściu.

Praca w tle i start po restarcie (jak w meshtastic-ha-bridge):

```bash
screen -dmS sandi_bridge /bin/zsh -c 'cd ~/ha-dessmonitor/tools/mqtt_bridge && ./run.sh'
```

```bash
(crontab -l 2>/dev/null; echo "@reboot screen -dmS sandi_bridge /bin/zsh -c 'cd ~/ha-dessmonitor/tools/mqtt_bridge && ./run.sh'") | crontab -
```

macOS 15+ pilnuje dostępu do sieci lokalnej osobno dla każdego programu. Python z
Homebrew uruchomiony z crona lub launchd może dostać `No route to host`, chociaż
`ping` działa. Wtedy uruchom mostek raz z Terminala i zezwól na dostęp do sieci
lokalnej (Ustawienia systemowe → Prywatność i ochrona → Sieć lokalna).

## Home Assistant

Urządzenie „Sandi Solar” pojawi się samo. Klucze, `unique_id` i tematy discovery są
te same co w szkicu ESP32 (`homeassistant/sensor/sandi/<klucz>/config`,
`unique_id` `sandi_<klucz>`). Nie uruchamiaj obu naraz.

| Temat | Treść |
| :--- | :--- |
| `sandi/state` | JSON ze wszystkimi wartościami (retained), co `POLL_INTERVAL` s |
| `sandi/status` | `online` / `offline` (offline po 3 nieudanych odczytach i po rozłączeniu) |

Telemetria co 10 s, ustawienia co 60 s (`POLL_INTERVAL`, `SETTINGS_INTERVAL`).
Pozostałe zmienne opisuje `.env.example`.

## Test bez sprzętu

```bash
cd tools/mqtt_bridge && .venv/bin/python test_sandi_bridge.py
```

Sprawdza parsowanie `sandi_map.h` i dekodowanie wartości na odczytach z prawdziwego
falownika.

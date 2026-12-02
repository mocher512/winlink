# WinLink Tray — Companion dla Windows 10 / 11 + Home Assistant

Lekka aplikacja w zasobniku systemowym (System Tray), zastępująca **HASS.Agent** oraz **ClickMonitorDDC**:

- **Dynamiczna ikona w zasobniku** pokazująca aktualną jasność ekranu (`0–100`) oraz znaczniki statusu:
  - **zielona kropka** (prawy górny róg) — włączona Auto-jasność,
  - **ikona żarówki** (lewy górny róg) — zapalona złota = aktywna synchronizacja podświetlenia Ambient, zgaszona szara = wyłączona,
  - **czerwona kropka** (prawy dolny róg) — brak połączenia z MQTT.
- **Scroll kółkiem myszy nad ikoną w zasobniku** płynnie zmienia jasność wszystkich monitorów co 5% (DPI-aware dla monitorów 4K).
- **Podwójny klik na ikonę** przełącza Auto-jasność (bez otwierania okna); **lewy klik** otwiera bezramkowy panel w stylu Apple Control Center zakotwiczony nad paskiem zadań:
  - Kafelki szybkich przełączników **Auto · WŁ/WYŁ** oraz **Ambient · WŁ/WYŁ**.
  - Płynne suwaki pigułkowe (**Wszystkie**, **Monitor zewnętrzny DDC/CI**, **Ekran laptopa WMI**) oraz **Głośności Windows**.
  - **Kalibracja 2 monitorów (`⚙ Ustawienia → Jasność monitorów`)**: niezależne limity **Min/Max Auto (system/HA)** (zsynchronizowane dwukierunkowo z Home Assistant), **offset**, **mnożnik (skala)** oraz **Min/Max osobno dla każdego ekranu** z podglądem i testem na żywo.
  - Szybkie progi jasności (`20% / 50% / 80% / 100%`), przyciski multimedialne (**Poprzedni / Play-Pauza / Następny / Wycisz**), telemetria **CPU · RAM · GPU** oraz **Wygaś / Blokuj / Uśpij**.
- **Pełna telemetria przez MQTT Auto-Discovery** (każda grupa może być włączana/wyłączana w **⚙ Ustawienia** — wyłączone sensory znikają z Home Assistant):
  - CPU %, **częstotliwość CPU (`MHz`)**, RAM %, GPU %, Bateria % / ładowanie / moc baterii (`W`), bieżący ruch sieciowy **Download / Upload (`Mbps`)**, aktywne okno, status odtwarzania audio, czas pracy.
  - **Opcjonalna integracja z LibreHardwareMonitor** (`http://127.0.0.1:8085/data.json`): temperatury **CPU / GPU / Dysku**, obroty wentylatora (**RPM**) oraz **moc pakietu CPU (`W`)** nawet przy 100% na zasilaczu.
- **Zdalny Touchpad (z Drag & Drop) i Klawiatura w przeglądarce (`http://<IP>:8765`)** — sterowanie kursorem (1 palec ruch/klik, 2 palce scroll/PPM, przycisk Drag lub podwójne stuknięcie z przytrzymaniem), wpisywanie tekstu z pełną obsługą polskich znaków (`KEYEVENTF_UNICODE`) oraz klawisze specjalne (`Esc`, `Win`, `Alt+Tab`, `Enter`).
- **Audio Keep-Alive** (opcjonalne w **⚙ Ustawienia**) — niesłyszalny sygnał `-90 dBFS`, dzięki któremu wzmacniacze / USB DAC (np. Arylic) nie przechodzą w uśpienie.

---

## Szybka instalacja (Windows 10 / 11)

### Opcja 1 — Jedna komenda w PowerShell (bez instalowania Gita)
```powershell
irm https://raw.githubusercontent.com/mocher512/winlink/main/install-winlink.ps1 | iex
```

### Opcja 2 — Przez Git
```powershell
git clone https://github.com/mocher512/winlink.git "$env:TEMP\winlink"; & "$env:TEMP\winlink\install-winlink.ps1"
```

### Opcja 3 — Lokalnie z folderu
1. Pobierz repozytorium lub skopiuj pliki `install-winlink.bat`, `install-winlink.ps1`, `winlink.py`.
2. **Kliknij dwukrotnie `install-winlink.bat`**.
3. Instalator automatycznie:
   - sprawdzi i doinstaluje **Pythona 3.11+** (przez `winget`),
   - utworzy środowisko w `C:\Users\<Użytkownik>\winlink\.venv`,
   - poprosi o dane brokera MQTT (adres, port, użytkownik, hasło),
   - doda skrót do autostartu Windows (`shell:startup\WinLink.lnk`) i uruchomi WinLink w zasobniku.
4. *(Windows 11)* Kliknij `^` obok zegara i przeciągnij ikonę **WinLink** na pasek zadań (aplikacja używa stałego ID zasobnika `1001`, więc Windows zapamiętuje przypięcie).

---

## Gotowy widok w Home Assistant

Po uruchomieniu WinLink urządzenie `<NazwaKomputera> WinLink` pojawia się automatycznie w **Ustawienia → Urządzenia oraz usługi → MQTT**.

W folderze [`homeassistant/`](homeassistant/) znajdziesz gotowe szablony YAML do wklejenia w dashboardzie Home Assistant (wymagane karty z HACS: **Mushroom** oraz **card-mod**):

- [`homeassistant/dashboard_card.yaml`](homeassistant/dashboard_card.yaml) — kompaktowa karta komputera z:
  - nagłówkiem (status Online/Offline, aktywne okno, głośność, jasność, kliknięcie ikony otwiera Touchpad),
  - dynamicznym paskiem chipów telemetrii (**CPU, MHz, RAM, GPU, Bateria, Temp. CPU/GPU/Dysku, Wentylator RPM, Moc W, Sieć Down/Up**) — nieaktywne lub wyłączone w WinLink sensory ukrywają się automatycznie,
  - suwakami głośności i jasności,
  - paskiem przycisków multimediów i zasilania (z potwierdzeniem dla Uśpij / Restart / Wyłącz).
- [`homeassistant/touchpad_subview.yaml`](homeassistant/touchpad_subview.yaml) — pełnoekranowy podwidok `panel` z wbudowanym zdalnym Touchpadem i Klawiaturą (`http://<IP_KOMPUTERA>:8765/`).

> Wystarczy zamienić `mypc` na nazwę swojego komputera (małymi literami) oraz `<IP_KOMPUTERA>` na jego lokalny adres IP.

---

## Zmiana ustawień i odinstalowanie

- **Ustawienia:** kliknij `⚙` w panelu WinLink lub PPM na ikonę w zasobniku → **⚙ Ustawienia...** (MQTT, autostart, serwer Touchpad, Audio Keep-Alive, LibreHardwareMonitor i wybór wysyłanych grup sensorów).
- **Odinstalowanie:** PPM → **Zakończ WinLink**, usuń skrót `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\WinLink.lnk` oraz folder `C:\Users\<Użytkownik>\winlink`.

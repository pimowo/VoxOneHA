# VoxOneHA

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub release](https://img.shields.io/github/release/pimowo/VoxOneHA.svg)](https://GitHub.com/pimowo/VoxOneHA/releases/)

Integracja Home Assistant dla radioodtwarzaczy **VoxOne GEN2** (API `voxone.v2`).

Komunikacja jest wyłącznie lokalna (LAN): REST `/api/v2/*` i WebSocket `/api/v2/ws` (tylko do odczytu, local_push). **Nie wymaga MQTT.**

## Zgodność

| VoxOneHA | Firmware VoxOne (MAIN) | Home Assistant |
|---|---|---|
| **2.0.0** | **2.0.12 lub nowszy** (GEN2, źródło Home Assistant, `POST /api/v2/ha/media`) | 2025.1 lub nowszy |
| 1.1.x | GEN1 (stare API, `/ws`) | — |

Wersja 2.0.0 **nie obsługuje firmware GEN1** i nie migruje wpisów 1.x: stary wpis trzeba usunąć i dodać urządzenie ponownie. Przy starszym firmware GEN2 (< 2.0.12) integracja zgłasza ostrzeżenie, a odtwarzanie mediów z HA jest niedostępne.

## Funkcje

- **Odtwarzacz (`media_player`)**: stan i funkcje zależne od aktywnego źródła.
  - Radio: PLAY/STOP, następna/poprzednia stacja, wybór stacji z przeglądarki mediów (`voxone://station/N`). Radio LIVE nie ma pauzy.
  - Bluetooth: PLAY/PAUSE według telefonu.
  - Home Assistant: odtwarzanie mediów i STOP.
  - W trybie LINE (`outputMode=line`) nie ma sterowania głośnością ani wyciszeniem.
- **Wybór źródła (`select`)**: Radio / Bluetooth / Home Assistant, spośród źródeł oferowanych przez urządzenie.
- **Sensory**: Wi-Fi RSSI (dBm), czas działania, bitrate aktualnego strumienia (kbps).
- **Bez przycisku restartu**: GEN2 nie udostępnia bezpiecznego endpointu restartu, więc encja `button` z 1.x została usunięta.

## Odtwarzanie mediów z Home Assistant (TTS, dzwonki, ogłoszenia)

Home Assistant jest w VoxOne **zwykłym źródłem**. Firmware nie ma automatów: samo otrzymanie adresu mediów nigdy nie przełącza źródła. Próba wysłania mediów, gdy źródło HA nie jest aktywne, kończy się odpowiedzią `409 source_not_active`.

Całą orkiestrację wykonuje ta integracja, po wywołaniu `media_player.play_media` z adresem mediów (także z `media_source` / TTS):

1. zapamiętuje stan: aktywne źródło oraz stację radia i to, czy grała;
2. wybiera źródło Home Assistant i czeka, aż urządzenie je zgłosi;
3. wysyła `POST /api/v2/ha/media` z URL-em i osobnymi polami metadanych (`title`, `artist`, `album`, `contentType`). Metadane nie są doklejane do URL-a;
4. czeka na koniec: `finished`, `error` albo limit czasu;
5. przywraca poprzedni stan. Jeśli radio grało, gra ta sama stacja; jeśli radio było zatrzymane, zostaje zatrzymane.

Integracja **nie przywraca** stanu, gdy w trakcie mediów użytkownik:
- zmienił źródło (na urządzeniu, w WWW lub w HA),
- nacisnął STOP,
- albo urządzenie przeszło w czuwanie.

Nowe media wysłane w trakcie zastępują poprzednie. Przywrócony zostanie stan sprzed pierwszych mediów.

**Adresy mediów:**
- Firmware **2.0.13+**: `http://` i `https://`. Dla `https://` radio sprawdza certyfikat: zaufany łańcuch do publicznego CA (pakiet CA ESP-IDF), nazwę hosta i daty ważności. Certyfikat self-signed, wydany dla innej nazwy albo wygasły jest odrzucany (atrybut `error`, np. `tls cert_untrusted`). Bez aktualnego czasu (przed synchronizacją SNTP) połączenie `https://` nie jest nawiązywane (`time_unavailable`). HA w sieci lokalnej z certyfikatem self-signed: ustaw wewnętrzny URL `http://…`.
- Firmware 2.0.12: tylko `http://`; `https://` jest odrzucany (`tls_unverified`).
- URL może mieć do 768 bajtów i nie może zawierać danych logowania (`user@host`).

## Instalacja

### HACS
1. HACS → Integracje → Custom repositories.
2. Wklej `https://github.com/pimowo/VoxOneHA` i wybierz kategorię **Integration**.
3. Wyszukaj **VoxOne**, kliknij **Download** i zrestartuj HA.

### Ręcznie
Skopiuj folder `custom_components/voxoneha` do `config/custom_components/` i zrestartuj HA.

## Konfiguracja

1. **Ustawienia → Urządzenia i usługi → Dodaj integrację → VoxOne**.
2. Podaj dane:
   - **Host / IP** radia (zalecana rezerwacja DHCP) i **Port** (domyślnie `80`).
   - **Hasło administratora** VoxOne. Urządzenie musi mieć już utworzone konto. Bez konta (`setup_required`) dokończ najpierw konfigurację w WWW urządzenia.

Tożsamością urządzenia jest `host:port`; GEN2 nie udostępnia MAC ani mDNS, więc nie ma automatycznego wykrywania. Po zmianie hasła HA poprosi o ponowne uwierzytelnienie.

Integracja loguje się jak przeglądarka: sesja w ciasteczku `vx_session` i token CSRF trzymane tylko w pamięci. Po wygaśnięciu sesji (401, zamknięcie WS 4001) integracja loguje się ponownie. Hasło nie trafia do logów.

## Połączenie i odporność

- Po zerwaniu WebSocketu integracja łączy się ponownie z odstępami 1 → 60 s.
- Jeśli urządzenie zgłasza limit połączeń (`503 ws_limit`), integracja czeka zgodnie z `Retry-After`.
- Po `seq`/`rev` poza kolejnością integracja prosi o `resync`.
- Brak ramek serwera przez 45 s (serwer wysyła ping co 20 s) oznacza zerwane połączenie.
- Maksymalny czas życia sesji WS (8 h) jest obsługiwany przez zwykłe ponowne połączenie.

## Rozwiązywanie problemów

- **Nie można połączyć**: sprawdź IP/port i czy HA jest w tej samej sieci co radio.
- **Błąd uwierzytelnienia**: sprawdź hasło administratora VoxOne.
- **Media HA nie grają**: sprawdź, czy radio ma dostęp do URL mediów, a dla `https://`, czy certyfikat jest publicznie zaufany i ważny. Przy źródle HA atrybuty odtwarzacza `ha_state` i `error` pokazują przyczynę.

## Testy (deweloperskie)

```
python -m unittest discover -s tests
```

Zgłoszenia: [Issues](https://github.com/pimowo/VoxOneHA/issues).

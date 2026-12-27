# spotify-cdn-fix

Скрипт для исправления пропавших **обложек альбомов и картинок Spotify** (а также картинки в статусе Spotify внутри Discord), когда CDN картинок Spotify заблокирован провайдером или DPI.

## В чём проблема

Spotify отдаёт обложки с `i.scdn.co`. Во многих сетях DPI блокирует этот домен **по TLS SNI**: TCP-соединение устанавливается, но TLS-хендшейк зависает — картинки не загружаются, хотя музыка играет через другие серверы Spotify.

Бывает два варианта блокировки:

- **Блок по IP** — `i.scdn.co` резолвится в недоступный IP, но те же картинки отдаёт Fastly CDN Spotify (`146.75.118.248` / `146.75.118.250` / `199.232.174.248` / `199.232.174.250`). Достаточно записи в `/etc/hosts`.
- **Блок по TLS SNI** (сейчас самый распространённый) — хендшейк к `i.scdn.co` зависает **на любом IP**, потому что DPI смотрит SNI. Те же Fastly-IP отдают те же самые изображения с другим SNI, например `mosaic.scdn.co` (сертификат `*.scdn.co` покрывает и `i.scdn.co`). Поскольку `/etc/hosts` не меняет SNI, скрипт поднимает локальный TLS-прокси:
  - генерирует локальный CA и сертификат для `i.scdn.co`, устанавливает CA в хранилище доверия ОС,
  - добавляет `127.0.0.1 i.scdn.co` в hosts,
  - запускает в фоне прокси на `127.0.0.1:443`, который обращается к Fastly с `SNI=mosaic.scdn.co` и `Host: i.scdn.co`,
  - перед изменением hosts проводит полную самопроверку цепочки.

Кроме Python 3 не требуется ничего (для генерации сертификатов нужен стандартный `openssl`). Поддерживаются Linux, macOS и Windows.

## Использование

### Linux / macOS

```bash
# Диагностика (root не нужен): определяет блок по IP или по SNI
python3 spotify_cdn_fix.py status

# Исправить (прокси при блоке по SNI, либо запись в hosts при блоке по IP)
sudo python3 spotify_cdn_fix.py

# Убрать изменение, остановить прокси и удалить локальный CA
sudo python3 spotify_cdn_fix.py revert
```

### Windows

Запустите из терминала **от имени администратора**:

```powershell
py spotify_cdn_fix.py status
py spotify_cdn_fix.py
py spotify_cdn_fix.py revert
```

Если `i.scdn.co` уже доступен, скрипт ничего не меняет. Флаг `--force` перезаписывает маппинг принудительно (например, чтобы заменить ручные записи в hosts на управляемый блок).

После этого **полностью закройте и откройте Spotify** (и Discord, если нужна картинка в статусе Spotify).

### Параметры

| Параметр | По умолчанию | Назначение |
| --- | --- | --- |
| `--hosts-file ПУТЬ` | `/etc/hosts` (Windows: `%SystemRoot%\System32\drivers\etc\hosts`) | использовать другой файл hosts |
| `--state-dir ПУТЬ` | каталог данных ОС (`~/.local/share/spotify-cdn-fix` в Linux) | сертификаты, конфиг, PID и лог локального прокси |
| `--port ПОРТ` | `443` | порт локального прокси (порты < 1024 требуют root в Linux/macOS) |
| `--upstream-ip IP` | определяется автоматически | переопределить Fastly-IP |
| `--sni ХОСТ` | `mosaic.scdn.co` | переопределить исходящий TLS SNI |
| `--timeout СЕК` | `4.0` | таймаут проверок |
| `--force` | выкл | перезаписать маппинг, даже если `i.scdn.co` работает |

Команда `daemon` запускает прокси в foreground; `apply` запускает его в фоне. Лог пишется в `<state-dir>/proxy.log`.

### Проверка на временном файле hosts

```bash
python3 spotify_cdn_fix.py --hosts-file /tmp/hosts.test --state-dir /tmp/state.test --port 18443 --force apply
python3 spotify_cdn_fix.py --hosts-file /tmp/hosts.test --state-dir /tmp/state.test --port 18443 status
python3 spotify_cdn_fix.py --hosts-file /tmp/hosts.test --state-dir /tmp/state.test revert
```

Юнит-тесты (только стандартная библиотека):

```bash
python3 -m unittest -v test_spotify_cdn_fix.py
# с живой сквозной проверкой прокси:
SPOTIFY_CDN_FIX_LIVE=1 python3 -m unittest -v test_spotify_cdn_fix.py
```

### Если прокси не заработал

- `status` показывает, запущен ли прокси и проходит ли самопроверка (доверие к локальному CA в системе + реальная загрузка обложки).
- В Linux Spotify/Discord — это Chromium/Electron: если доступен `certutil`, CA дополнительно добавляется в `~/.pki/nssdb`. Если у вас **Flatpak/Snap**-сборка Spotify, у неё изолированное хранилище сертификатов — скопируйте `<state-dir>/ca.crt` в хранилище песочницы либо используйте обычную сборку.
- Если прокси не удалось запустить, смотрите `<state-dir>/proxy.log` (например, порт 443 занят → запустите с `--port`).
- Меню медиа в GNOME Shell загружает обложки через GIO/GVFS (`gvfsd-http`). `apply`/`revert` автоматически перезапускают `gvfsd-http`; если картинка закешировалась до фикса, переключите трек или перезайдите в сеанс.
- `revert` останавливает прокси, удаляет локальный CA и записи из hosts; рядом сохраняется бэкап с временной меткой (`hosts.bak-...`).

## Телефон и роутер

На Android/iOS без root нельзя редактировать `/etc/hosts` и запустить локальный TLS-прокси, но DNS-rewrite в сети поможет **только при блокировке по IP**:

- **Домашний роутер / AdGuard Home / Pi-hole / dnsmasq:**
  - добавьте DNS-переопределение (local A record): `i.scdn.co` → `146.75.118.248`
  - пример для dnsmasq:
    ```
    address=/i.scdn.co/146.75.118.248
    ```
- **Android:** укажите **Private DNS** на ваш AdGuard Home / NextDNS (DoT) и добавьте rewrite в панели сервиса.
- **iPhone:** установите профиль DoT/DoH, указывающий на тот же DNS-сервис.

Если DPI блокирует по SNI, DNS-rewrite **не поможет** — нужен VPN либо клиент/прокси с поддержкой ECH.

## Откат

```bash
sudo python3 spotify_cdn_fix.py revert
```

Останавливает прокси, удаляет локальный CA, убирает управляемый блок и записи `i.scdn.co` из hosts и сбрасывает DNS-кеш.

## Лицензия

MIT

# spotify-cdn-fix

Скрипт для исправления пропавших **обложек альбомов и картинок Spotify** (а также картинки в статусе Spotify внутри Discord), когда CDN картинок Spotify заблокирован провайдером или DPI.

## В чём проблема

Spotify отдаёт обложки с `i.scdn.co`, который часто резолвится в Akamai (`2.16.56.x`). В некоторых сетях (в частности, в России) TCP-соединение устанавливается, но TLS/HTTP зависает — картинки не загружаются, хотя музыка играет через другие серверы Spotify.

Те же изображения доступны через Fastly CDN Spotify (`199.232.174.248` / `199.232.174.250`). Если направить `i.scdn.co` на Fastly IP, картинки снова начинают грузиться.

## Что делает скрипт

1. Проверяет, доступен ли `i.scdn.co` сейчас.
2. Ищет Fastly IP, который отдаёт `https://i.scdn.co/image/...` с валидным сертификатом: проверяет кандидатов из DNS `mosaic.scdn.co`, `image-cdn-fa.spotifycdn.com` и запасные IP.
3. Делает бэкап файла hosts и добавляет управляемый блок:
   ```
   # >>> spotify-cdn-fix >>>
   199.232.174.248 i.scdn.co
   # <<< spotify-cdn-fix <<<
   ```
4. Сбрасывает DNS-кеш.
5. Напоминает перезапустить Spotify (и Discord).

Кроме Python 3 ничего не нужно. Поддерживаются Linux, macOS и Windows.

## Использование

### Linux / macOS

```bash
# Проверить состояние (root не нужен)
python3 spotify_cdn_fix.py status

# Исправить
sudo python3 spotify_cdn_fix.py

# Убрать изменение
sudo python3 spotify_cdn_fix.py revert
```

### Windows

Запустите из терминала **от имени администратора**:

```powershell
py spotify_cdn_fix.py status
py spotify_cdn_fix.py
py spotify_cdn_fix.py revert
```

Если `i.scdn.co` уже доступен, скрипт ничего не меняет. Флаг `--force` перезаписывает маппинг принудительно (например, чтобы заменить ручные записи в hosts на управляемый блок):

```bash
sudo python3 spotify_cdn_fix.py --force
```

После этого **полностью закройте и откройте Spotify** (и Discord, если нужна картинка в статусе Spotify).

### Проверка на временном файле hosts

```bash
python3 spotify_cdn_fix.py --hosts-file /tmp/hosts.test --force apply
python3 spotify_cdn_fix.py --hosts-file /tmp/hosts.test revert
```

## Телефон и роутер

На Android/iOS без root нельзя редактировать `/etc/hosts`, но можно применить тот же DNS-rewrite в сети:

- **Домашний роутер / AdGuard Home / Pi-hole / dnsmasq:**
  - Добавьте DNS-переопределение (local A record): `i.scdn.co` → `199.232.174.248`
  - Пример для dnsmasq:
    ```
    address=/i.scdn.co/199.232.174.248
    ```
- **Android:** укажите **Private DNS** на ваш AdGuard Home / NextDNS (DoT) и добавьте rewrite в панели сервиса (в NextDNS — *Rewrites*, в AdGuard Home — *DNS rewrites*).
- **iPhone:** установите профиль DoT/DoH, указывающий на тот же DNS-сервис.

Если Fastly IP перестанет работать, запустите скрипт на компьютере ещё раз — он проверит актуальный IP, после чего обновите DNS-переопределение.

## Откат

```bash
sudo python3 spotify_cdn_fix.py revert
```

Удаляет управляемый блок и записи `i.scdn.co` из hosts. Рядом сохраняется бэкап предыдущего файла (`hosts.bak-...`).

## Лицензия

MIT

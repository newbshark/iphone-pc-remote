# iPhone PC Remote — Wayland / Hyprland Control Center

Локальный веб-пульт и REST API для управления Linux-ПК (**Arch Linux + Hyprland + PipeWire**) с iPhone по домашней Wi-Fi сети — без облаков, сторонних библиотек и лишних процессов.

Интерфейс выполнен как **iOS Control Center PWA**: матовое стекло, капсульные ползунки громкости и яркости, виджет плеера (MPRIS), переключение воркспейсов Hyprland, мост буфера обмена и поддержка **Быстрых команд iOS / Siri**.

---

## Возможности

* **Пульт (iOS Control Center):**
  * Управление любым MPRIS-плеером (`gdbus`): Play/Pause, следующий/предыдущий трек, перемотка `±10 с`.
  * Плавные слайдеры громкости (`wpctl`) и яркости экрана (`systemd-logind` / `intel_backlight`).
  * Быстрые тумблеры: Mute звука, Mute микрофона, «Не беспокоить» (`swaync-client`), Fullscreen.
* **Окна (Hyprland):**
  * Переключение воркспейсов `1–9` и `Scratchpad` с индикацией занятых экранов.
  * Сенсорное кольцо фокуса (`movefocus`), Fullscreen, Toggle Float, закрытие окна и запуск приложений (`kitty`, `chromium`, `dolphin`, `fuzzel`).
* **Мост (Clipboard, URL, Keys, Screen):**
  * Двусторонний буфер обмена Wayland (`wl-paste` / `wl-copy`) и ввод текста (`wtype`).
  * Открытие `http`/`https` ссылок на ПК и быстрый предпросмотр скриншота экрана (`grim`).
* **Система и Siri:**
  * Телеметрия CPU, температуры (`x86_pkg_temp`), RAM и аккумуляторов (`BAT*`).
  * Переключение аудиовыходов PipeWire (`pactl`) и безопасные действия питания с Action Sheet подтверждением.
  * Готовый эндпоинт `/api/shortcut` для **Apple Shortcuts** и голосовых команд Siri.

---

## Безопасность

* **Нулевые внешние зависимости:** только стандартная библиотека Python 3 (`http.server.ThreadingHTTPServer`) и нативный фронтенд (`HTML/CSS/JS`).
* **Авторизация:** при первом запуске генерируются случайный API-токен и 6-значный PIN-код в `.remote_auth.json` с правами `0600` (исключён из Git через `.gitignore`).
* **Защита от перебора и инъекций:**
  * Сравнение секретов через `hmac.compare_digest` + rate-limit (блокировка на 60 с после 10 неверных попыток ввода PIN с одного IP).
  * Все системные вызовы выполняются без `shell=True` со строгим allowlist приложений, клавиш и `http/https`-схем.
  * Заголовки `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`.

---

## Быстрый старт

1. Клонируйте репозиторий и запустите сервер:
   ```bash
   git clone https://github.com/newbshark/iphone-pc-remote.git
   cd iphone-pc-remote
   ./start.sh
   ```
   В терминале появятся **PIN-код**, **токен** и локальный адрес вида `http://192.168.x.x:8765/?token=...`.

2. При активном фаерволе UFW разрешите доступ из домашней подсети к порту `8765`:
   ```bash
   sudo ufw allow from 192.168.0.0/16 to any port 8765 proto tcp
   ```

3. Откройте ссылку в **Safari на iPhone** и при желании закрепите на рабочем столе: **«Поделиться» → «На экран „Домой“»**.

---

## Автозапуск через systemd (user service)

Отредактируйте путь `ExecStart` в `iphone-remote.service` (по умолчанию `%h/iphone-pc-remote/server.py`) и включите юнит:

```bash
mkdir -p ~/.config/systemd/user
cp iphone-remote.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now iphone-remote.service
```

---

## Интеграция с Apple Shortcuts (Siri)

В приложении **«Команды»** используйте действие **«Получить содержимое URL»**:
* **URL:** `http://<IP-ПК>:8765/api/shortcut`
* **Метод:** `POST` (тело `JSON`)
* **Заголовок:** `X-Remote-Token: <ваш токен или PIN>`

Примеры JSON:
```json
{"action": "power_lock"}
{"action": "mute_toggle"}
{"action": "open_url", "url": "https://example.com"}
{"action": "clipboard", "text": "Текст с iPhone"}
```

## Лицензия

[MIT](LICENSE)

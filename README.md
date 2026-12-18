# Family Quota Guard

Клиент-серверный сервис и плагин для **Google Antigravity**, контролирующий лимиты использования моделей **Gemini** и **Claude / GPT** на аккаунтах семейной группы **Google AI Ultra (5x)** (а также 20x / Pro / Custom).

## Возможности
- **Индивидуальный счётчик на каждом аккаунте**: по умолчанию **50% подписки Ultra 5x** раздельно по пулам **Gemini** и **Claude / GPT** в 5-часовом и 7-дневном окнах.
- **Гибкое управление для администратора**: изменение % квоты, выбор режима ограничения (`hard_block` / `heavy_only_block` / `warn_only`), пороги предупреждений (80% / 95%), блокировка тяжёлых субагентов, бонусы, сброс счётчика, пауза аккаунта.
- **Калибровка по реальным лимитам подписки**:
  - Учёт фактического расхода токенов из `transcript.jsonl` (инкрементальное сканирование с дедупликацией).
  - Калибровка по реальному % остатка из `Settings → Usage` или вставке вывода `agy /usage`.
  - Автоматическая фиксация реальных `quota exhausted` событий от сервера Google.
- **Два интерфейса управления**:
  1. Встроенный **MCP App UI** прямо в Antigravity (вкладка «Мой лимит» + защищённая PIN/токеном вкладка «Админ-панель»).
  2. Отдельная **Web Admin UI** на сервере (`http://<server>:8787/`), доступная с браузера и телефона.

## Быстрый старт (локально / LAN)
1. Запустите сервер:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\server\start-server.ps1
   ```
   При первом запуске создаётся `server\data\admin-bootstrap.json` с `adminToken` и `adminAccountToken`.
2. Установите плагин на ПК администратора:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\plugin\install-windows.ps1 -ServerUrl "http://127.0.0.1:8787" -AccountToken "<adminAccountToken>"
   ```
3. Откройте Web Admin UI (`http://127.0.0.1:8787/`) или «Family Quota Guard» в боковой панели Antigravity, добавьте участников семьи и установите им `dist\family-quota-guard.zip` с их `AccountToken`.

## Деплой в облако бесплатно 24/7 (Cloudflare Workers + D1)
Серверная часть полностью портирована на **Cloudflare Workers + D1 (SQLite)** — работает 24/7 с постоянным HTTPS (`*.workers.dev`) без вашего ПК и без привязки карты:
```powershell
powershell -ExecutionPolicy Bypass -File .\cloudflare\deploy-cloudflare.ps1
```
Скрипт откроет браузер для бесплатного входа в Cloudflare, создаст БД D1, применит `schema.sql`, задаст секретный токен администратора, задеплоит Worker и автоматически подключит ваш локальный плагин.

## Деплой на VPS (Docker)
```bash
cd server
docker compose up -d --build
```

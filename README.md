# Family Quota Guard v3.0

Клиент-серверный сервис и плагин для **Google Antigravity**, контролирующий лимиты использования моделей **Gemini** и **Claude / GPT** на аккаунтах семейной группы **Google AI Ultra (5x)** (а также 20x / Pro / Custom).

## Архитектура v3.0
- **100% авторитетный учёт 5ч и 7д квот напрямую от Google:** сервер и плагин получают точные остатки и время сброса по всем 4 окнам (`Gemini 5ч`, `Gemini 7д`, `Claude / GPT 5ч`, `Claude / GPT 7д`) из Antigravity Language Server (`GetUserStatus`) и автономного CLI `agy -p "/usage" --output-format json` (работает даже без `ls-endpoint.json`).
- **Локальная предпроверка стоимости задачи (`estimate_task_cost`):** перед запуском запросов и тяжёлых субагентов хуки `PreInvocation` / `PreToolUse` и карточка UI локально оценивают ожидаемый расход токенов и `%` квоты (по хвосту `transcript.jsonl`, сложности промпта и модели).
- **Мульти-устройства без ограничений:** один `Account Token` (`fqg_usr_...`) объединяет неограниченное число ПК одного участника (`account_devices`), расход суммируется в единый профиль, а в админке доступна пауза по каждому устройству.
- **Гибкое управление для администратора:** изменение % квоты, режимы (`hard_block` / `heavy_only_block` / `warn_only`), пороги предупреждений (`80%` / `95%`), блокировка тяжёлых субагентов, сброс счётчиков и пауза аккаунтов/устройств.
- **Два интерфейса управления:**
  1. Встроенный **MCP App UI** прямо в Antigravity (вкладки «Мой лимит», «Админ-панель», «Подключение»).
  2. Отдельная **Web Admin UI** на сервере, доступная из браузера и с телефона.

## Быстрый старт (облако Cloudflare Workers + D1, 24/7)
Рекомендуемый режим: сервер работает 24/7 на **Cloudflare Workers + D1 (SQLite)** с постоянным HTTPS (`*.workers.dev`).

1. Деплой сервера:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\cloudflare\deploy-cloudflare.ps1
   ```
2. Быстрая 1-клик установка плагина на Windows:
   - Положите `family-quota-guard.zip` и нужный `.bat` (`install-admin-pc.bat`, `install-dellsin-pc.bat` или `install-easy.bat`) в одну папку и запустите двойным щелчком.
   - Либо через PowerShell:
     ```powershell
     powershell -ExecutionPolicy Bypass -File .\plugin\install-windows.ps1 -ServerUrl "https://<your-worker>.workers.dev" -AccountToken "<accountToken>"
     ```

## Быстрый старт (локально / LAN / Docker)
1. Запустите локальный сервер:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\server\start-server.ps1
   ```
   При первом запуске создаётся `server\data\admin-bootstrap.json` с `adminToken` и `adminAccountToken`.
2. Или поднимите в Docker:
   ```bash
   cd server
   docker compose up -d --build
   ```

---
name: family-quota-guard
description: Управление лимитами подписки Google AI Ultra (5x) для семейной группы напрямую по данным Google (Gemini и Claude/GPT), вход по логину/паролю, резервный сервер и перенос на выделенную VM.
---

# Family Quota Guard (v4.0)

Плагин считывает актуальные 5-часовые и 7-дневные квоты **напрямую с серверов Google** через тихое подключение к локальному Antigravity Language Server (`RetrieveUserQuotaSummary` + `GetUserStatus`) по пулам **Gemini** и **Claude / GPT**. Локальный подсчёт токенов и вызовы `agy.cmd` удалены. Хуки `PreInvocation` / `PreToolUse` работают 100% локально; синхронизация с сервером идёт только после ответа модели (`PostInvocation`) и на `Stop`.

## Основные действия

1. **Проверить лимиты / войти в аккаунт:** вызовите `open_quota_guard` (вкладка «Family Quota Guard»). Вход для участников и администратора выполняется по **логину и паролю** (`client_login` / `client_logout`).
2. **Калибровка / ручная правка `%`:** администратор может передать реальный остаток `Settings → View Usage` (инструмент `calibrate_quota`), либо вручную задать `%` и режимы в админ-панели MCP App / Web Admin UI (`https://family-quota-guard.b14meequotares.workers.dev/`).
3. **Кластер, резерв и переезд на VM:** в разделе «Кластер» админки настраивается 1 резервный сервер (`backupServerUrl`), экспорт/импорт `state-bundle`, `pull-from-server` и автопереадресация клиентов (`redirectServerUrl`).

# Family Quota Guard Plugin (v3.0)

Плагин для **Google Antigravity**, который встраивается в среду через lifecycle-хуки (`PreInvocation`, `PostInvocation`, `Stop`, `PreToolUse`) и MCP App UI (`Family Quota Guard`).

## Как работает v3.0
- Синхронизирует живые 5-часовые и 7-дневные остатки напрямую от Google (`GetUserStatus` + автономный `agy -p "/usage" --output-format json`) с облачным сервером (`Cloudflare Workers + D1`).
- Перед выполнением задач локально оценивает ожидаемый расход токенов и `%` квоты (`estimate_task_cost`) и отображает прогноз в UI.
- Поддерживает неограниченное число ПК на один `Account Token` (`account_devices`).

## Установка на ПК (Windows)
1. **В 1 клик (рекомендуется):** положите `family-quota-guard.zip` и нужный батник (`install-admin-pc.bat`, `install-dellsin-pc.bat` или `install-easy.bat`) в одну папку и запустите `.bat` двойным щелчком.
2. **Через PowerShell** (адрес облачного сервера `https://family-quota-guard.b14meequotares.workers.dev` прописан по умолчанию):
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -AccountToken "<токен_участника>"
   ```
3. Перезапуск Antigravity не требуется — плагин подхватится со следующего хода.

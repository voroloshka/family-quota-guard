# Family Quota Guard Plugin

Плагин для **Google Antigravity**, который встраивается в среду через lifecycle-хуки (`PreInvocation`, `PostInvocation`, `Stop`, `PreToolUse`) и MCP App UI (`Family Quota Guard`).

## Установка на ПК участника семьи (Windows)
1. Распакуйте `family-quota-guard.zip` и `install-windows.ps1` в одну папку.
2. Запустите PowerShell от имени пользователя:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -ServerUrl "http://<IP_или_домен_сервера>:8787" -AccountToken "<токен_участника>"
   ```
3. Перезапуск Antigravity не требуется — плагин подхватится со следующего хода.

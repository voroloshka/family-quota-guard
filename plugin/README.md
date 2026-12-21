# Family Quota Guard Plugin (v4.0)

Плагин для **Google Antigravity**, который встраивается через lifecycle-хуки (`PreInvocation`, `PostInvocation`, `Stop`, `PreToolUse`) и MCP App UI (`Family Quota Guard`).

## Как работает v4.0
- Получает 5-часовые и 7-дневные остатки **напрямую от Google** через тихое подключение к локальному Antigravity Language Server (`RetrieveUserQuotaSummary` + `GetUserStatus`) — без локальных догадок по токенам и без запуска `agy.cmd` (никаких мигающих CMD-окон).
- `PreInvocation` и `PreToolUse` работают **100% локально**; синхронизация с сервером происходит только после ответа модели (`PostInvocation`) и на `Stop` (с дедупликацией 5 сек).
- Вход и управление — **по логину и паролю** (один профиль на любое количество ПК).
- Поддерживает **основной + 1 резервный сервер** и **автоматический переезд** при включённом `redirectServerUrl`.

## Установка (Windows)
1. Скачайте и запустите **[install-family-quota-guard.bat](https://github.com/voroloshka/family-quota-guard/releases/latest/download/install-family-quota-guard.bat)** — он автоматически загрузит свежий `family-quota-guard.zip` из GitHub Releases.
2. Введите свой **логин и пароль**.
3. Либо через PowerShell (из распакованной папки):
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -Login "<логин>" -Interactive
   ```
Перезапуск Antigravity не требуется — плагин подхватится со следующего хода.

# Быстрый старт Family Quota Guard v3.0 на новом ПК (Windows)

5-часовая и 7-дневная квоты подтягиваются напрямую от Google автоматически, а перед запуском задач плагин локально оценивает ожидаемый расход токенов.

## Вариант 1 — в 1 клик без ввода токенов (рекомендуется)
1. Скачайте с Google Диска в одну папку **`family-quota-guard.zip`** и нужный батник:
   - Для твоего второго ПК (**Администратор**): **`install-admin-pc.bat`**
   - Для ПК товарища (**DELLSIN**): **`install-dellsin-pc.bat`**
2. Запустите скачанный `.bat` двойным щелчком — сервер, токен аккаунта и (для админа) `Admin Token` пропишутся автоматически.

## Вариант 2 — универсальный установщик (для новых участников)
1. Скачайте с Google Диска в одну папку **`family-quota-guard.zip`** и **`install-easy.bat`**.
2. Запустите **`install-easy.bat`** двойным щелчком.
3. Вставьте **`Account Token`** (`fqg_usr_...` — см. `USERS_AND_SERVER_RU.md` или веб-админку `https://family-quota-guard.b14meequotares.workers.dev/`).
4. Перезапускать Antigravity не нужно — плагин подхватится со следующего хода.

## Вариант 3 — одной командой PowerShell
```powershell
powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -AccountToken "fqg_usr_..."
```
*(Адрес облачного сервера `https://family-quota-guard.b14meequotares.workers.dev` уже прописан по умолчанию.)*

## Если сервер `*.workers.dev` не открывается из-за DNS провайдера / VPN
Поставьте в настройках сети/VPN DNS **`1.1.1.1`** / **`8.8.8.8`** или добавьте строку в `C:\Windows\System32\drivers\etc\hosts` (от имени администратора):
```text
104.21.33.245 family-quota-guard.b14meequotares.workers.dev
```

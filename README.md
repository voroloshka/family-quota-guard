# Family Quota Guard v4.0

Клиент-серверный сервис и плагин для **Google Antigravity**, контролирующий лимиты подписки **Google AI Ultra (5x)** (а также 20x / Pro / Custom) между аккаунтами семейной группы для моделей **Gemini** и **Claude / GPT**.

## Что нового в v4.0
1. **100% прямой учёт квот от Google (без локального подсчёта токенов и без мигающих CMD):** плагин считывает живые остатки и время сброса по всем 4 окнам напрямую из работающего Antigravity Language Server (`RetrieveUserQuotaSummary` + `GetUserStatus`) через тихое автообнаружение. Вызов `agy.cmd` и локальное угадывание токенов полностью удалены.
2. **Минимум запросов к серверу и защита от отвалов D1:** `PreInvocation` и `PreToolUse` работают **100% локально** (0 HTTP-запросов). Синхронизация отправляется только после ответа модели (`PostInvocation`) и на `Stop` (с 5-секундной дедупликацией). В Cloudflare Worker добавлен компактный `quota_ledger` (4 строки на участника) и 60-секундный кэш изолята (`0` чтений D1 на `/healthz`, `/api/v1/health` и тёплых чтениях).
3. **Простой вход по логину и паролю:** для администратора и участников семьи больше не нужно копировать `fqg_adm_...` / `fqg_usr_...` токены. Один логин и пароль работают в Web Admin UI, во вкладке Family Quota Guard в Antigravity и в установщике.
4. **Основной сервер + 1 резервный + перескок на выделенную VM в 1 команду:** Cloudflare Workers используется как основа (`primary` + `1 backup` с асинхронной зеркальной репликацией). При необходимости весь кластер переносится на Linux VM через `state-bundle` (`server/install-linux.sh --import-from ... --set-redirect`), а все клиенты автоматически переключаются на новый URL через `redirectServerUrl`.
5. **Актуальная дистрибуция на GitHub (с зеркалом на Google Диск):** готовый установщик и архивы публикуются в **GitHub Releases** — товарищи скачивают плагин напрямую по публичной ссылке без доступов к Google Диску.

## Скачать и установить плагин (Windows)
1. Скачайте последний релиз (публичный, без логина на GitHub):
   - **[install-family-quota-guard.bat](https://github.com/voroloshka/family-quota-guard/releases/latest/download/install-family-quota-guard.bat)** (сам скачает свежий `family-quota-guard.zip` и запустит установку)
   - Архив плагина: [family-quota-guard.zip](https://github.com/voroloshka/family-quota-guard/releases/latest/download/family-quota-guard.zip)
2. Запустите `install-family-quota-guard.bat` двойным щелчком.
3. Введите **логин и пароль**, выданные администратором (адрес сервера `https://family-quota-guard.b14meequotares.workers.dev` и резервный `https://family-quota-guard.b14meequota.workers.dev` уже заданы по умолчанию).

Или одной командой PowerShell (из распакованной папки):
```powershell
powershell -ExecutionPolicy Bypass -File .\plugin\install-windows.ps1 -Login "<ваш_логин>" -Interactive
```

## Серверная часть

### 1. Cloudflare Workers + D1 (основной + 1 резервный)
```powershell
powershell -ExecutionPolicy Bypass -File .\cloudflare\deploy-cloudflare.ps1 -BackupServerUrl "https://family-quota-guard.b14meequota.workers.dev"
```
На Linux/macOS:
```bash
bash cloudflare/deploy-cloudflare.sh --backup-url "https://family-quota-guard.b14meequota.workers.dev"
```
При первом запуске (или обновлении v3 → v4) задайте логин и пароль администратора в мастере или передайте `-AdminLogin` / `-AdminPassword`.

### 2. Быстрый перескок на выделенную Linux VM (1 команда)
```bash
sudo bash server/install-linux.sh --port 8787 \
  --import-from "https://family-quota-guard.b14meequotares.workers.dev" \
  --source-login admin --source-password "<ПАРОЛЬ_АДМИНА>" \
  --public-url "https://quota.example.com" --set-redirect
```
Скрипт переносит все аккаунты, пароли (PBKDF2 100k — 100% совместимость с Cloudflare WebCrypto), устройства, лимиты и `quota_ledger`, запускает `systemd`-сервис и включает автопереадресацию клиентов (`redirectServerUrl`).

### 3. Docker (альтернатива)
```bash
cd server
docker compose up -d --build
```

## Сборка релиза и тесты
```bash
python3 scripts/build_release.py
python3 -m unittest discover -s tests -v
python3 -m unittest cloudflare/test/e2e_worker_test.py -v
```

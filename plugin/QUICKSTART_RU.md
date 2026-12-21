# Быстрый старт Family Quota Guard v4.0 на Windows

Квоты (5ч и 7д для Gemini и Claude/GPT) берутся **напрямую от Google** из работающего Antigravity — без локального подсчёта токенов и без мигающих CMD-окон.

## Вариант 1 — в 1 клик через GitHub (рекомендуется, без токенов)
1. Скачайте **`install-family-quota-guard.bat`** по прямой ссылке:
   `https://github.com/voroloshka/family-quota-guard/releases/latest/download/install-family-quota-guard.bat`
2. Запустите его двойным щелчком — он сам скачает свежий `family-quota-guard.zip` с GitHub Releases и распакует плагин.
3. Введите ваш **логин и пароль** (выдаются администратором в веб-админке `https://family-quota-guard.b14meequotares.workers.dev/`).
   - Основной сервер (`b14meequotares.workers.dev`) и резервный (`b14meequota.workers.dev`) прописаны автоматически.
   - При переезде на выделенную VM плагин переключится на новый адрес сам.
4. Перезапускать Antigravity не нужно — плагин подхватится со следующего хода.

## Вариант 2 — офлайн (из зеркала на Google Диске)
1. Положите в одну папку `family-quota-guard.zip` и `install-family-quota-guard.bat` (или `install-easy.bat`).
2. Запустите батник двойным щелчком и введите логин и пароль.

## Вариант 3 — одной командой PowerShell
```powershell
powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -Login "<ваш_логин>" -Interactive
```

## Если `*.workers.dev` не открывается из-за DNS провайдера / VPN
Поставьте в настройках сети/VPN DNS **`1.1.1.1`** / **`8.8.8.8`**.

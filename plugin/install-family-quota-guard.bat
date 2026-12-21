@echo off
chcp 65001 >nul
setlocal
set "HERE=%~dp0"
set "RELEASE_URL=https://github.com/voroloshka/family-quota-guard/releases/latest/download/family-quota-guard.zip"
set "TMPDIR=%TEMP%\fqg_install"

if exist "%HERE%install-windows.ps1" if exist "%HERE%plugin.json" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%HERE%install-windows.ps1" -Interactive
    goto :done
)

if exist "%TMPDIR%" rmdir /s /q "%TMPDIR%"
mkdir "%TMPDIR%"

if exist "%HERE%family-quota-guard.zip" (
    echo [*] Распаковка локального family-quota-guard.zip...
    powershell -NoProfile -Command "Expand-Archive -Force -LiteralPath '%HERE%family-quota-guard.zip' -DestinationPath '%TMPDIR%'"
) else (
    echo [*] Скачивание последней версии Family Quota Guard с GitHub...
    powershell -NoProfile -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -Uri '%RELEASE_URL%' -OutFile '%TMPDIR%\family-quota-guard.zip'; Expand-Archive -Force -LiteralPath '%TMPDIR%\family-quota-guard.zip' -DestinationPath '%TMPDIR%'"
    if errorlevel 1 (
        echo [!] Не удалось скачать релиз с GitHub.
        echo     Положите family-quota-guard.zip рядом с этим файлом и запустите снова.
        goto :cleanup
    )
)

if exist "%TMPDIR%\install-windows.ps1" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%TMPDIR%\install-windows.ps1" -Interactive
) else (
    echo [!] В архиве не найден install-windows.ps1
)

:cleanup
if exist "%TMPDIR%" rmdir /s /q "%TMPDIR%" >nul 2>&1

:done
echo.
pause

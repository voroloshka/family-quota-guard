@echo off
chcp 65001 >nul
setlocal
set "HERE=%~dp0"

if exist "%HERE%install-windows.ps1" if exist "%HERE%plugin.json" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%HERE%install-windows.ps1" -Interactive
    goto :done
)

if exist "%HERE%family-quota-guard.zip" (
    set "TMPDIR=%TEMP%\fqg_install"
    if exist "%TMPDIR%" rmdir /s /q "%TMPDIR%"
    mkdir "%TMPDIR%"
    powershell -NoProfile -Command "Expand-Archive -Force -LiteralPath '%HERE%family-quota-guard.zip' -DestinationPath '%TMPDIR%'"
    if exist "%TMPDIR%\install-windows.ps1" (
        powershell -NoProfile -ExecutionPolicy Bypass -File "%TMPDIR%\install-windows.ps1" -Interactive
    ) else (
        echo [!] В архиве не найден install-windows.ps1
    )
    rmdir /s /q "%TMPDIR%" >nul 2>&1
    goto :done
)

echo [!] Положите family-quota-guard.zip рядом с install-easy.bat или запустите из распакованной папки.

:done
echo.
pause

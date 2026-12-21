@echo off
setlocal
set "HERE=%~dp0"
set "RELEASE_URL=https://github.com/voroloshka/family-quota-guard/releases/latest/download/family-quota-guard.zip"
set "TMPDIR=%TEMP%\fqg_install"

if not exist "%HERE%install-windows.ps1" goto :check_zip
if not exist "%HERE%plugin.json" goto :check_zip
powershell -NoProfile -ExecutionPolicy Bypass -File "%HERE%install-windows.ps1" -Interactive
goto :done

:check_zip
if exist "%TMPDIR%" rmdir /s /q "%TMPDIR%"
mkdir "%TMPDIR%"
if exist "%HERE%family-quota-guard.zip" goto :extract_local
echo [*] Downloading latest Family Quota Guard from GitHub...
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -Uri '%RELEASE_URL%' -OutFile '%TMPDIR%\family-quota-guard.zip'; Expand-Archive -Force -LiteralPath '%TMPDIR%\family-quota-guard.zip' -DestinationPath '%TMPDIR%'"
if errorlevel 1 goto :dl_failed
goto :run_ps

:extract_local
echo [*] Extracting local family-quota-guard.zip...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -Force -LiteralPath '%HERE%family-quota-guard.zip' -DestinationPath '%TMPDIR%'"
if errorlevel 1 goto :dl_failed
goto :run_ps

:dl_failed
echo [!] Failed to download or extract family-quota-guard.zip.
echo     Place family-quota-guard.zip next to this .bat file and try again.
goto :cleanup

:run_ps
if not exist "%TMPDIR%\install-windows.ps1" goto :missing_ps1
powershell -NoProfile -ExecutionPolicy Bypass -File "%TMPDIR%\install-windows.ps1" -Interactive
goto :cleanup

:missing_ps1
echo [!] install-windows.ps1 not found inside archive.

:cleanup
if exist "%TMPDIR%" rmdir /s /q "%TMPDIR%" >nul 2>&1

:done
echo.
pause

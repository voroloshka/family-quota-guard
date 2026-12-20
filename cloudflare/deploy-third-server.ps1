param(
    [string]$ExistingServerUrl = "",
    [string]$WorkerName = "family-quota-guard",
    [switch]$ForceNewCloudflareLogin,
    [switch]$AllowSameAccount,
    [switch]$MakePrimary,
    [switch]$SkipConfigureLocalPlugin,
    [string]$BackupJsonPath = ""
)

$ErrorActionPreference = "Stop"
$env:WRANGLER_HIDE_BANNER = "true"

$cfDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $cfDir
$distDir = Join-Path $repoRoot "dist"
$creds3Path = Join-Path $cfDir "cloudflare-credentials-server3.json"
$toml3Path = Join-Path $cfDir "wrangler.server3.toml"
$pluginDataDir = Join-Path $env:USERPROFILE ".gemini\antigravity\plugin_data\family-quota-guard"

if ([string]::IsNullOrWhiteSpace($BackupJsonPath)) {
    $BackupJsonPath = Join-Path $distDir "users-and-server-backup.json"
}

$server1Url = "https://family-quota-guard.b14meequota.workers.dev"
$server2Url = "https://family-quota-guard.b14meequotares.workers.dev"
$existingAccountIds = @("abfb8536367dcb55f35addb83e23e63c")

# 1. Load adminToken + users from backup JSON (with fallback to local client-config.json)
$adminToken = ""
$usersToSeed = @()

if (Test-Path -LiteralPath $BackupJsonPath) {
    $bkp = Get-Content -LiteralPath $BackupJsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($bkp.server -and $bkp.server.adminToken) {
        $adminToken = [string]$bkp.server.adminToken
    }
    if ($bkp.users) {
        foreach ($u in $bkp.users) {
            if ($u.id -and $u.accountToken) {
                $usersToSeed += $u
            }
        }
    }
}

$localCfgPath = Join-Path $pluginDataDir "client-config.json"
if (Test-Path -LiteralPath $localCfgPath) {
    try {
        $lcfg = Get-Content -LiteralPath $localCfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if (-not $adminToken -and $lcfg.adminToken) {
            $adminToken = [string]$lcfg.adminToken
        }
        if ($usersToSeed.Count -eq 0 -and $lcfg.accountToken) {
            $usersToSeed += [PSCustomObject]@{
                id = "admin"
                displayName = "Администратор"
                isAdmin = $true
                enabled = $true
                accountToken = [string]$lcfg.accountToken
                gemini5hPct = 50
                gemini7dPct = 50
                claude5hPct = 50
                claude7dPct = 50
                enforcementMode = "warn_only"
                warnPct1 = 80
                warnPct2 = 95
                blockHeavySubagents = $false
            }
        }
    } catch {}
}

if ([string]::IsNullOrWhiteSpace($adminToken)) {
    $bytes = New-Object byte[] 16
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $adminToken = "fqg_adm_" + ([System.BitConverter]::ToString($bytes).Replace("-", "").ToLower())
}

$adminSeedUser = $usersToSeed | Where-Object { $_.id -eq "admin" -or $_.isAdmin } | Select-Object -First 1
$adminAccountToken = if ($adminSeedUser -and $adminSeedUser.accountToken) { [string]$adminSeedUser.accountToken } else { "" }

Push-Location $cfDir
try {
    $server3Url = ""
    if (-not [string]::IsNullOrWhiteSpace($ExistingServerUrl)) {
        $server3Url = $ExistingServerUrl.Trim().TrimEnd("/")
        Write-Host "[Mode B] Provisioning existing 3rd server: $server3Url"
    } else {
        Write-Host "[Mode A] Deploying 3rd server on Cloudflare Workers + D1..."
        if (-not (Test-Path -LiteralPath (Join-Path $cfDir "node_modules"))) {
            Write-Host "[1/7] Installing Wrangler dependencies..."
            cmd /c "npm install"
            if ($LASTEXITCODE -ne 0) { throw "npm install failed" }
        }

        Write-Host "[2/7] Syncing Web Admin UI..."
        cmd /c "node scripts/sync_web_admin.mjs"
        if ($LASTEXITCODE -ne 0) { throw "sync_web_admin.mjs failed" }

        if ($ForceNewCloudflareLogin) {
            Write-Host "[3/7] Logging out previous Cloudflare session and opening login..."
            cmd /c "npx wrangler logout 2>&1" | Out-Null
            cmd /c "npx wrangler login"
            if ($LASTEXITCODE -ne 0) { throw "wrangler login failed" }
        }

        $whoamiOut = cmd /c "npx wrangler whoami 2>&1" | Out-String
        if ($LASTEXITCODE -ne 0 -or $whoamiOut -match "not authenticated|Please run") {
            Write-Host "Opening browser for Cloudflare login (use the 3rd Cloudflare account)..."
            cmd /c "npx wrangler login"
            if ($LASTEXITCODE -ne 0) { throw "wrangler login failed" }
            $whoamiOut = cmd /c "npx wrangler whoami 2>&1" | Out-String
        }

        if (-not $AllowSameAccount) {
            foreach ($knownId in $existingAccountIds) {
                if ($whoamiOut -match $knownId) {
                    throw "Wrangler is still logged into an existing server account ($knownId). Run with -ForceNewCloudflareLogin to log into the 3rd Cloudflare account (or pass -AllowSameAccount)."
                }
            }
        }

        Write-Host "[4/7] Ensuring D1 database 'family-quota-guard-db' on 3rd account..."
        $dbId = $null
        $dbListRaw = cmd /c "npx wrangler d1 list --json"
        if ($LASTEXITCODE -eq 0 -and $dbListRaw) {
            try {
                $dbs = $dbListRaw | ConvertFrom-Json
                $found = $dbs | Where-Object { $_.name -eq "family-quota-guard-db" } | Select-Object -First 1
                if ($found -and $found.uuid) { $dbId = [string]$found.uuid }
            } catch {}
        }
        if (-not $dbId) {
            $createOut = cmd /c "npx wrangler d1 create family-quota-guard-db 2>&1" | Out-String
            if ($createOut -match 'database_id\s*[:=]\s*"([0-9a-fA-F-]+)"' -or $createOut -match '"uuid"\s*:\s*"([0-9a-fA-F-]+)"') {
                $dbId = $Matches[1]
            } else {
                throw "Failed to create or parse D1 database_id:`n$createOut"
            }
        }

        $toml3Content = @"
name = "$WorkerName"
main = "src/index.js"
compatibility_date = "2026-01-01"

[[d1_databases]]
binding = "DB"
database_name = "family-quota-guard-db"
database_id = "$dbId"
"@
        $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
        [System.IO.File]::WriteAllText($toml3Path, $toml3Content + "`n", $utf8NoBom)

        Write-Host "[5/7] Applying schema.sql to 3rd D1 ($dbId)..."
        cmd /c "npx wrangler d1 execute family-quota-guard-db --config wrangler.server3.toml --remote --file=schema.sql --yes"
        if ($LASTEXITCODE -ne 0) { throw "D1 schema migration failed" }

        Write-Host "[6/7] Setting QUOTA_ADMIN_TOKEN secret..."
        $tmpSecretFile = Join-Path $cfDir ".tmp_secret3"
        [System.IO.File]::WriteAllText($tmpSecretFile, $adminToken, $utf8NoBom)
        try {
            cmd /c "npx wrangler secret put QUOTA_ADMIN_TOKEN --config wrangler.server3.toml < .tmp_secret3"
            if ($LASTEXITCODE -ne 0) { throw "Failed to set QUOTA_ADMIN_TOKEN secret" }
        } finally {
            if (Test-Path -LiteralPath $tmpSecretFile) { Remove-Item -LiteralPath $tmpSecretFile -Force }
        }

        Write-Host "[7/7] Deploying 3rd Worker..."
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $deployOut = (& cmd /c "npx wrangler deploy --config wrangler.server3.toml 2>&1") | Out-String
            $deployExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        Write-Host $deployOut
        if ($deployExit -ne 0) {
            if ($deployOut -match "register a workers\.dev subdomain") {
                throw "На 3-м аккаунте Cloudflare нужно один раз зарегистрировать субдомен *.workers.dev: откройте Cloudflare Dashboard -> Workers & Pages -> Create/Subdomain и задайте имя, затем перезапустите скрипт (без -ForceNewCloudflareLogin)."
            }
            throw "wrangler deploy failed"
        }

        if ($deployOut -match '(https://[a-zA-Z0-9._-]+\.workers\.dev)') {
            $server3Url = $Matches[1].TrimEnd("/")
        } else {
            throw "Could not extract *.workers.dev URL from wrangler deploy output."
        }
    }

    # Seed admin + users + live LS calibration on Server #3
    Write-Host ""
    Write-Host "Seeding accounts and tokens on $server3Url ..."
    $admHeaders = @{
        "Content-Type" = "application/json"
        "User-Agent" = "FamilyQuotaGuard/3.0.0"
        "X-Admin-Token" = $adminToken
    }

    $bootBody = @{
        displayName = if ($adminSeedUser -and $adminSeedUser.displayName) { [string]$adminSeedUser.displayName } else { "Администратор" }
        forceSyncToken = $true
    }
    if ($adminAccountToken) {
        $bootBody["adminAccountToken"] = $adminAccountToken
    }
    $bootResp = Invoke-RestMethod -Uri "$server3Url/api/v1/admin/bootstrap" -Method Post -Headers $admHeaders -Body ($bootBody | ConvertTo-Json -Compress)
    if (-not $adminAccountToken -and $bootResp.adminAccountToken) {
        $adminAccountToken = [string]$bootResp.adminAccountToken
    }

    foreach ($u in $usersToSeed) {
        if ($u.id -eq "admin" -or $u.isAdmin) { continue }
        $accPayload = @{
            upsert = $true
            id = [string]$u.id
            displayName = if ($u.displayName) { [string]$u.displayName } else { [string]$u.id }
            email = if ($u.email) { [string]$u.email } else { "" }
            accountToken = [string]$u.accountToken
            enabled = if ($null -ne $u.enabled) { [bool]$u.enabled } else { $true }
            gemini5hPct = if ($null -ne $u.gemini5hPct) { [double]$u.gemini5hPct } else { 50.0 }
            gemini7dPct = if ($null -ne $u.gemini7dPct) { [double]$u.gemini7dPct } else { 50.0 }
            claude5hPct = if ($null -ne $u.claude5hPct) { [double]$u.claude5hPct } else { 50.0 }
            claude7dPct = if ($null -ne $u.claude7dPct) { [double]$u.claude7dPct } else { 50.0 }
            enforcementMode = if ($u.enforcementMode) { [string]$u.enforcementMode } else { "warn_only" }
            warnPct1 = if ($null -ne $u.warnPct1) { [double]$u.warnPct1 } else { 80.0 }
            warnPct2 = if ($null -ne $u.warnPct2) { [double]$u.warnPct2 } else { 95.0 }
            blockHeavySubagents = if ($null -ne $u.blockHeavySubagents) { [bool]$u.blockHeavySubagents } else { $false }
        }
        $null = Invoke-RestMethod -Uri "$server3Url/api/v1/admin/accounts" -Method Post -Headers $admHeaders -Body ($accPayload | ConvertTo-Json -Depth 4)
        Write-Host "  Synced user: $($u.id) ($($u.displayName))"
    }

    $lsSnapPath = Join-Path $pluginDataDir "ls-snapshot.json"
    if (Test-Path -LiteralPath $lsSnapPath) {
        try {
            $lsObj = Get-Content -LiteralPath $lsSnapPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $null = Invoke-RestMethod -Uri "$server3Url/api/v1/admin/calibrate" -Method Post -Headers $admHeaders -Body (@{ lsSnapshot = $lsObj } | ConvertTo-Json -Depth 8)
            Write-Host "  Synced live Google LS quota snapshot to Server #3."
        } catch {
            Write-Host "  Warning: could not push ls-snapshot.json to Server #3: $($_.Exception.Message)"
        }
    }

    $outCreds = [ordered]@{
        updatedAt = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        workerUrl = $server3Url
        adminAccountId = "admin"
        hasAdminToken = $true
        hasAdminAccountToken = [bool]$adminAccountToken
    }
    $outCreds | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $creds3Path -Encoding UTF8

    if (-not $SkipConfigureLocalPlugin -and $adminAccountToken) {
        if ($MakePrimary) {
            $primaryUrl = $server3Url
            $fallbackJoined = "$server2Url,$server1Url"
        } else {
            $primaryUrl = $server2Url
            $fallbackJoined = "$server1Url,$server3Url"
        }

        Write-Host ""
        Write-Host "Updating local Antigravity plugin (Primary=$primaryUrl, Fallbacks=$fallbackJoined)..."
        powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $repoRoot "plugin\install-windows.ps1") `
            -ServerUrl $primaryUrl -FallbackServerUrl $fallbackJoined -AccountToken $adminAccountToken -AdminToken $adminToken
        powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $repoRoot "plugin\package-plugin.ps1")

        $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
        $adminBatPath = Join-Path $distDir "install-admin-pc.bat"
        if (Test-Path -LiteralPath $adminBatPath) {
            $adminBat = @"
@echo off
chcp 65001 >nul
setlocal
set "HERE=%~dp0"

if not exist "%HERE%family-quota-guard.zip" (
    echo [!] Положите family-quota-guard.zip рядом с install-admin-pc.bat
    pause
    exit /b 1
)

set "TMPDIR=%TEMP%\fqg_install"
if exist "%TMPDIR%" rmdir /s /q "%TMPDIR%"
mkdir "%TMPDIR%"
powershell -NoProfile -Command "Expand-Archive -Force -LiteralPath '%HERE%family-quota-guard.zip' -DestinationPath '%TMPDIR%'"
if exist "%TMPDIR%\install-windows.ps1" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%TMPDIR%\install-windows.ps1" -ServerUrl "$primaryUrl" -FallbackServerUrl "$fallbackJoined" -AccountToken "$adminAccountToken" -AdminToken "$adminToken"
) else (
    echo [!] В архиве не найден install-windows.ps1
)
rmdir /s /q "%TMPDIR%" >nul 2>&1
echo.
pause
"@
            [System.IO.File]::WriteAllText($adminBatPath, $adminBat, $utf8NoBom)
        }

        $dellsinUser = $usersToSeed | Where-Object { $_.id -eq "dellsin" } | Select-Object -First 1
        $dellsinBatPath = Join-Path $distDir "install-dellsin-pc.bat"
        if ($dellsinUser -and $dellsinUser.accountToken -and (Test-Path -LiteralPath $dellsinBatPath)) {
            $dellsinTok = [string]$dellsinUser.accountToken
            $dellsinBat = @"
@echo off
chcp 65001 >nul
setlocal
set "HERE=%~dp0"

if not exist "%HERE%family-quota-guard.zip" (
    echo [!] Положите family-quota-guard.zip рядом с install-dellsin-pc.bat
    pause
    exit /b 1
)

set "TMPDIR=%TEMP%\fqg_install"
if exist "%TMPDIR%" rmdir /s /q "%TMPDIR%"
mkdir "%TMPDIR%"
powershell -NoProfile -Command "Expand-Archive -Force -LiteralPath '%HERE%family-quota-guard.zip' -DestinationPath '%TMPDIR%'"
if exist "%TMPDIR%\install-windows.ps1" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%TMPDIR%\install-windows.ps1" -ServerUrl "$primaryUrl" -FallbackServerUrl "$fallbackJoined" -AccountToken "$dellsinTok"
) else (
    echo [!] В архиве не найден install-windows.ps1
)
rmdir /s /q "%TMPDIR%" >nul 2>&1
echo.
pause
"@
            [System.IO.File]::WriteAllText($dellsinBatPath, $dellsinBat, $utf8NoBom)
        }
    }

    $uri3 = [System.Uri]$server3Url
    Write-Host ""
    Write-Host "=========================================================="
    Write-Host "3rd Server ready: $server3Url"
    if ($uri3.Host -match "\.workers\.dev$") {
        Write-Host "Hosts fallback (if ISP blocks *.workers.dev):"
        Write-Host "  104.21.33.245 $($uri3.Host)"
    }
    Write-Host "=========================================================="
} finally {
    Pop-Location
}

param(
    [string]$AdminLogin = "admin",
    [string]$AdminPassword = "",
    [string]$BackupServerUrl = "",
    [string]$ConfigPath = "",
    [string]$DatabaseName = "family-quota-guard-db",
    [switch]$DeployBackup,
    [switch]$SkipLogin,
    [switch]$SkipConfigureLocalPlugin
)

$ErrorActionPreference = "Stop"
$env:WRANGLER_HIDE_BANNER = "true"
$cfDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $cfDir
$credsPath = Join-Path $cfDir "cloudflare-credentials.json"
$tomlPath = if (-not [string]::IsNullOrWhiteSpace($ConfigPath)) {
    Resolve-Path -LiteralPath $ConfigPath | Select-Object -ExpandProperty Path
} else {
    Join-Path $cfDir "wrangler.toml"
}
$wranglerArg = if (-not [string]::IsNullOrWhiteSpace($ConfigPath)) { "-c `"$tomlPath`"" } else { "" }

function ConvertFrom-SecureStringPlain([Security.SecureString]$Sec) {
    if (-not $Sec) { return "" }
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Sec)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

Push-Location $cfDir
try {
    if (-not (Test-Path -LiteralPath (Join-Path $cfDir "node_modules"))) {
        Write-Host "[1/8] Installing Wrangler dependencies..."
        cmd /c "npm install"
        if ($LASTEXITCODE -ne 0) { throw "npm install failed" }
    }

    Write-Host "[2/8] Syncing Web Admin UI..."
    cmd /c "node scripts/sync_web_admin.mjs"
    if ($LASTEXITCODE -ne 0) { throw "sync_web_admin.mjs failed" }

    if (-not $SkipLogin) {
        Write-Host "[3/8] Checking Cloudflare authentication..."
        $whoamiOut = cmd /c "npx wrangler whoami 2>&1" | Out-String
        if ($LASTEXITCODE -ne 0 -or $whoamiOut -match "not authenticated|Please run") {
            Write-Host "Opening browser for Cloudflare login..."
            cmd /c "npx wrangler login"
            if ($LASTEXITCODE -ne 0) { throw "wrangler login failed" }
            $whoamiVerify = cmd /c "npx wrangler whoami 2>&1" | Out-String
            if ($LASTEXITCODE -ne 0 -or $whoamiVerify -match "not authenticated|Please run") {
                throw "Cloudflare login was not completed. Authorize Wrangler in the browser and re-run."
            }
        }
    }

    Write-Host "[4/8] Ensuring D1 database '$DatabaseName'..."
    $tomlText = Get-Content -LiteralPath $tomlPath -Raw -Encoding UTF8
    if ($tomlText -match 'database_id\s*=\s*"00000000-0000-0000-0000-000000000000"') {
        $dbListRaw = cmd /c "npx wrangler d1 list --json"
        $dbId = $null
        if ($LASTEXITCODE -eq 0 -and $dbListRaw) {
            try {
                $dbs = $dbListRaw | ConvertFrom-Json
                $found = $dbs | Where-Object { $_.name -eq $DatabaseName } | Select-Object -First 1
                if ($found -and $found.uuid) { $dbId = [string]$found.uuid }
            } catch {}
        }
        if (-not $dbId) {
            $createOut = cmd /c "npx wrangler d1 create $DatabaseName 2>&1" | Out-String
            if ($createOut -match 'database_id\s*[:=]\s*"([0-9a-fA-F-]+)"' -or $createOut -match '"uuid"\s*:\s*"([0-9a-fA-F-]+)"') {
                $dbId = $Matches[1]
            } else {
                throw "Failed to create or parse D1 database_id:`n$createOut"
            }
        }
        $tomlText = $tomlText -replace '00000000-0000-0000-0000-000000000000', $dbId
        Set-Content -LiteralPath $tomlPath -Value $tomlText -Encoding UTF8
        Write-Host "Bound D1 database_id = $dbId"
    }

    Write-Host "[5/8] Applying schema.sql to remote D1..."
    cmd /c "npx wrangler d1 execute $DatabaseName $wranglerArg --remote --file=schema.sql --yes"
    if ($LASTEXITCODE -ne 0) { throw "D1 schema migration failed" }

    Write-Host "[6/8] Configuring QUOTA_ADMIN_TOKEN cluster secret..."
    $creds = $null
    if (Test-Path -LiteralPath $credsPath) {
        try { $creds = Get-Content -LiteralPath $credsPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { $creds = $null }
    }
    $adminToken = if ($creds -and $creds.adminToken) { [string]$creds.adminToken } else {
        $bytes = New-Object byte[] 16
        [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
        "fqg_adm_" + ([System.BitConverter]::ToString($bytes).Replace("-", "").ToLower())
    }

    $tmpSecretFile = Join-Path $cfDir ".tmp_secret"
    [System.IO.File]::WriteAllText($tmpSecretFile, $adminToken, [System.Text.UTF8Encoding]::new($false))
    try {
        cmd /c "npx wrangler secret put QUOTA_ADMIN_TOKEN $wranglerArg < .tmp_secret"
        if ($LASTEXITCODE -ne 0) { throw "Failed to set QUOTA_ADMIN_TOKEN secret" }
    } finally {
        if (Test-Path -LiteralPath $tmpSecretFile) { Remove-Item -LiteralPath $tmpSecretFile -Force }
    }

    Write-Host "[7/8] Deploying Worker v4.0.0 to Cloudflare..."
    $deployOut = cmd /c "npx wrangler deploy $wranglerArg" 2>&1 | Out-String
    Write-Host $deployOut
    if ($LASTEXITCODE -ne 0) { throw "wrangler deploy failed" }

    if ($deployOut -match '(https://[a-zA-Z0-9._-]+\.workers\.dev)') {
        $workerUrl = $Matches[1].TrimEnd("/")
    } elseif ($creds -and $creds.workerUrl) {
        $workerUrl = ([string]$creds.workerUrl).TrimEnd("/")
    } else {
        throw "Could not extract *.workers.dev URL from wrangler deploy output."
    }

    $resolvedLogin = if ([string]::IsNullOrWhiteSpace($AdminLogin)) { "admin" } else { $AdminLogin.Trim().ToLower() }
    $resolvedPassword = $AdminPassword
    if ([string]::IsNullOrWhiteSpace($resolvedPassword) -and -not $DeployBackup) {
        try {
            $authStatus = Invoke-RestMethod -Uri "$workerUrl/api/v1/auth/status" -Method Get -Headers @{ "User-Agent" = "FamilyQuotaGuard/4.0" }
            if ($authStatus.needsAdminSetup) {
                Write-Host ""
                Write-Host "Первый запуск v4.0: задайте пароль для администратора '$resolvedLogin'."
                $secPw = Read-Host "Введите пароль администратора (минимум 6 символов)" -AsSecureString
                $resolvedPassword = ConvertFrom-SecureStringPlain $secPw
            }
        } catch {}
    }

    Write-Host "[8/8] Bootstrapping admin account at $workerUrl ..."
    $headers = @{
        "Content-Type" = "application/json"
        "User-Agent" = "FamilyQuotaGuard/4.0"
        "X-Admin-Token" = $adminToken
    }
    $bootBody = @{
        login = $resolvedLogin
        displayName = "Администратор"
    }
    if (-not [string]::IsNullOrWhiteSpace($resolvedPassword)) {
        $bootBody["password"] = $resolvedPassword
    }
    $bootResp = Invoke-RestMethod -Uri "$workerUrl/api/v1/admin/bootstrap" -Method Post -Headers $headers -Body ($bootBody | ConvertTo-Json -Compress)
    $adminAcctToken = if ($bootResp.adminAccountToken) { [string]$bootResp.adminAccountToken } elseif ($creds -and $creds.adminAccountToken) { [string]$creds.adminAccountToken } else { "" }

    $resolvedBackupUrl = if (-not [string]::IsNullOrWhiteSpace($BackupServerUrl)) {
        $BackupServerUrl.TrimEnd("/")
    } elseif ($creds -and $creds.backupServerUrl) {
        ([string]$creds.backupServerUrl).TrimEnd("/")
    } else {
        ""
    }
    if (-not $DeployBackup -and -not [string]::IsNullOrWhiteSpace($resolvedBackupUrl) -and $resolvedBackupUrl -ne $workerUrl) {
        try {
            $clusterBody = @{
                backupServerUrl = $resolvedBackupUrl
                backupSyncSecret = $adminToken
            } | ConvertTo-Json -Compress
            Invoke-RestMethod -Uri "$workerUrl/api/v1/admin/cluster" -Method Patch -Headers $headers -Body $clusterBody | Out-Null
            Write-Host "Configured backup mirror -> $resolvedBackupUrl"
        } catch {
            Write-Warning "Could not configure backup mirror yet: $($_.Exception.Message)"
        }
    }

    $outCreds = [ordered]@{
        updatedAt = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        workerUrl = $workerUrl
        backupServerUrl = $resolvedBackupUrl
        adminLogin = $resolvedLogin
        adminToken = $adminToken
        adminAccountId = "admin"
        adminAccountToken = $adminAcctToken
    }
    if (-not $DeployBackup) {
        $outCreds | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $credsPath -Encoding UTF8
    }

    if ($DeployBackup) {
        Write-Host ""
        Write-Host "Backup Worker deployed at: $workerUrl"
        Write-Host "Remember to configure the same QUOTA_ADMIN_TOKEN or set backupSyncSecret in Primary Admin UI -> Cluster."
    } elseif (-not $SkipConfigureLocalPlugin -and $adminAcctToken) {
        Write-Host "Configuring local Antigravity plugin -> $workerUrl ..."
        $installArgs = @(
            "-ExecutionPolicy", "Bypass",
            "-File", (Join-Path $repoRoot "plugin\install-windows.ps1"),
            "-ServerUrl", $workerUrl,
            "-Login", $resolvedLogin,
            "-AccountToken", $adminAcctToken,
            "-AdminToken", $adminToken
        )
        if (-not [string]::IsNullOrWhiteSpace($resolvedBackupUrl)) {
            $installArgs += @("-BackupServerUrl", $resolvedBackupUrl)
        }
        powershell @installArgs
    }

    Write-Host ""
    Write-Host "=========================================================="
    Write-Host "Family Quota Guard v4.0.0 deployed on Cloudflare Workers!"
    Write-Host "Web Admin UI : $workerUrl/"
    if ($resolvedBackupUrl) {
        Write-Host "Backup URL   : $resolvedBackupUrl/"
    }
    Write-Host "Admin Login  : $resolvedLogin"
    Write-Host "Credentials  : $credsPath"
    Write-Host "=========================================================="
} finally {
    Pop-Location
}

param(
    [string]$ServerUrl = "",
    [string]$BackupServerUrl = "",
    [string]$FallbackServerUrl = "",
    [string]$Login = "",
    [string]$Password = "",
    [string]$AccountToken = "",
    [string]$AdminToken = "",
    [string]$OfflineBehavior = "use_cache",
    [string]$SourceDir = "",
    [switch]$Interactive
)

$ErrorActionPreference = "Stop"
$DefaultCloudUrl = "https://family-quota-guard.b14meequotares.workers.dev"
$DefaultBackupUrl = "https://family-quota-guard.b14meequota.workers.dev"

function ConvertFrom-SecureStringPlain([Security.SecureString]$Sec) {
    if (-not $Sec) { return "" }
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Sec)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

if ([string]::IsNullOrWhiteSpace($SourceDir)) {
    $SourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
}
if (-not (Test-Path -LiteralPath (Join-Path $SourceDir "plugin.json"))) {
    throw "plugin.json not found in $SourceDir"
}

$pluginsRoot = Join-Path $env:USERPROFILE ".gemini\config\plugins"
$targetDir = Join-Path $pluginsRoot "family-quota-guard"
New-Item -ItemType Directory -Path $pluginsRoot -Force | Out-Null

# Preserve existing client-config.json from either PLUGIN_ROOT\data or PLUGIN_DATA
$existingConfig = $null
$pluginDataDir = Join-Path $env:USERPROFILE ".gemini\antigravity\plugin_data\family-quota-guard"
$pluginDataCfgPath = Join-Path $pluginDataDir "client-config.json"
$existingConfigPath = Join-Path $targetDir "data\client-config.json"
foreach ($candPath in @($pluginDataCfgPath, $existingConfigPath)) {
    if (Test-Path -LiteralPath $candPath) {
        try {
            $cand = Get-Content -LiteralPath $candPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($cand -and ($cand.accountToken -or -not $existingConfig)) {
                $existingConfig = $cand
            }
        } catch {}
    }
}

New-Item -ItemType Directory -Path $targetDir -Force | Out-Null

$itemsToCopy = @(
    "plugin.json", "mcp_config.json", "hooks.json", "README.md", "QUICKSTART_RU.md",
    "install-family-quota-guard.bat", "install-easy.bat",
    "assets", "rules", "skills", "shared", "hooks", "mcp", "scripts"
)
foreach ($item in $itemsToCopy) {
    $src = Join-Path $SourceDir $item
    if (Test-Path -LiteralPath $src) {
        Copy-Item -LiteralPath $src -Destination $targetDir -Recurse -Force
    }
}

# Copy ui/dist only (skip node_modules)
$uiDistSrc = Join-Path $SourceDir "ui\dist"
if (Test-Path -LiteralPath $uiDistSrc) {
    $uiDistDst = Join-Path $targetDir "ui\dist"
    New-Item -ItemType Directory -Path $uiDistDst -Force | Out-Null
    Copy-Item -Path (Join-Path $uiDistSrc "*") -Destination $uiDistDst -Recurse -Force
}

# Resolve real python.exe path (skip Microsoft Store WindowsApps execution alias)
$pythonCandidates = @()
foreach ($cmdName in @("python", "python3")) {
    $found = Get-Command $cmdName -All -ErrorAction SilentlyContinue
    if ($found) {
        $pythonCandidates += ($found | ForEach-Object { $_.Source })
    }
}
$pythonCandidates += (Join-Path $env:LOCALAPPDATA "Python\bin\python.exe")
$pythonPath = $pythonCandidates |
    Where-Object { $_ -and ($_ -notmatch "\\WindowsApps\\") -and (Test-Path -LiteralPath $_) } |
    Select-Object -First 1
if (-not $pythonPath) {
    $pythonPath = if ($pythonCandidates.Count -gt 0) { $pythonCandidates[0] } else { "python" }
}

$utf8NoBom = [System.Text.UTF8Encoding]::new($false)

$mcpCfgPath = Join-Path $targetDir "mcp_config.json"
$mcpCfg = Get-Content -LiteralPath $mcpCfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
$mcpCfg.mcpServers.quota_guard.command = $pythonPath
$mcpJson = $mcpCfg | ConvertTo-Json -Depth 6
[System.IO.File]::WriteAllText($mcpCfgPath, $mcpJson + "`n", $utf8NoBom)

$hooksCfgPath = Join-Path $targetDir "hooks.json"
$hooksRaw = Get-Content -LiteralPath $hooksCfgPath -Raw -Encoding UTF8
$escapedPy = $pythonPath.Replace("\", "\\")
$hooksRaw = $hooksRaw.Replace('"python hooks\\quota_hook.py', "`"$escapedPy hooks\\quota_hook.py")
[System.IO.File]::WriteAllText($hooksCfgPath, $hooksRaw, $utf8NoBom)

$resolvedUrl = if (-not [string]::IsNullOrWhiteSpace($ServerUrl)) {
    $ServerUrl.TrimEnd("/")
} elseif ($existingConfig -and $existingConfig.serverUrl) {
    ([string]$existingConfig.serverUrl).TrimEnd("/")
} else {
    $DefaultCloudUrl
}

$resolvedBackupUrl = if (-not [string]::IsNullOrWhiteSpace($BackupServerUrl)) {
    $BackupServerUrl.TrimEnd("/")
} elseif (-not [string]::IsNullOrWhiteSpace($FallbackServerUrl)) {
    ($FallbackServerUrl -split "[,;]")[0].Trim().TrimEnd("/")
} elseif ($existingConfig -and $existingConfig.backupServerUrl) {
    ([string]$existingConfig.backupServerUrl).TrimEnd("/")
} else {
    $DefaultBackupUrl
}

$resolvedLogin = if (-not [string]::IsNullOrWhiteSpace($Login)) {
    $Login.Trim().ToLower()
} elseif ($existingConfig -and $existingConfig.login) {
    ([string]$existingConfig.login).Trim().ToLower()
} else {
    ""
}
$resolvedPassword = $Password
$resolvedAccTok = if (-not [string]::IsNullOrWhiteSpace($AccountToken)) {
    $AccountToken.Trim()
} elseif ($existingConfig -and $existingConfig.accountToken) {
    [string]$existingConfig.accountToken
} else {
    ""
}
$resolvedAdmTok = if (-not [string]::IsNullOrWhiteSpace($AdminToken)) {
    $AdminToken.Trim()
} elseif ($existingConfig -and $existingConfig.adminToken) {
    [string]$existingConfig.adminToken
} else {
    ""
}
$resolvedIsAdmin = if ($existingConfig -and $existingConfig.isAdmin) { [bool]$existingConfig.isAdmin } else { -not [string]::IsNullOrWhiteSpace($resolvedAdmTok) }

if ($Interactive) {
    Write-Host ""
    Write-Host "=== Установка Family Quota Guard v4.0 ==="
    Write-Host "Основной сервер : $resolvedUrl"
    if ($resolvedBackupUrl -and $resolvedBackupUrl -ne $resolvedUrl) {
        Write-Host "Резервный сервер: $resolvedBackupUrl"
    }
    $inUrl = Read-Host "Сервер (Enter - оставить $resolvedUrl)"
    if (-not [string]::IsNullOrWhiteSpace($inUrl)) {
        $resolvedUrl = $inUrl.Trim().TrimEnd("/")
    }
    $loginPrompt = if ($resolvedLogin) { "Логин участника (Enter - оставить '$resolvedLogin')" } else { "Логин участника (admin / dellsin / ...)" }
    $inLogin = Read-Host $loginPrompt
    if (-not [string]::IsNullOrWhiteSpace($inLogin)) {
        $resolvedLogin = $inLogin.Trim().ToLower()
    }
    if (-not [string]::IsNullOrWhiteSpace($resolvedLogin)) {
        $pwHint = if ($resolvedAccTok) { "Пароль (Enter - оставить текущий вход)" } else { "Пароль" }
        $secPw = Read-Host $pwHint -AsSecureString
        $plainPw = ConvertFrom-SecureStringPlain $secPw
        if (-not [string]::IsNullOrWhiteSpace($plainPw)) {
            $resolvedPassword = $plainPw
        }
    }
}

# Login via POST /api/v1/auth/login with failover to backup server and automatic redirectServerUrl jump
if (-not [string]::IsNullOrWhiteSpace($resolvedLogin) -and -not [string]::IsNullOrWhiteSpace($resolvedPassword)) {
    $candidates = @($resolvedUrl)
    if (-not [string]::IsNullOrWhiteSpace($resolvedBackupUrl) -and $resolvedBackupUrl -ne $resolvedUrl) {
        $candidates += $resolvedBackupUrl
    }
    $loginBody = @{ login = $resolvedLogin; password = $resolvedPassword } | ConvertTo-Json -Compress
    $loginHeaders = @{ "Content-Type" = "application/json"; "User-Agent" = "FamilyQuotaGuard/4.0" }
    $loginResp = $null
    $loginErr = ""

    foreach ($candUrl in $candidates) {
        try {
            $r = Invoke-RestMethod -Uri "$candUrl/api/v1/auth/login" -Method Post -Headers $loginHeaders -Body $loginBody -TimeoutSec 12
            if ($r -and ($r.sessionToken -or $r.accountToken)) {
                $loginResp = $r
                $resolvedUrl = $candUrl
                break
            }
        } catch {
            $loginErr = $_.Exception.Message
            if ($_.Exception.Response) {
                try {
                    $statusCode = [int]$_.Exception.Response.StatusCode
                    if ($statusCode -eq 401 -or $statusCode -eq 403) {
                        throw "Неверный логин или пароль (HTTP $statusCode)."
                    }
                } catch {
                    if ($_.Exception.Message -like "Неверный логин*") { throw }
                }
            }
        }
    }

    if (-not $loginResp) {
        throw "Не удалось войти на сервер ($($candidates -join ', ')): $loginErr"
    }

    $resolvedAccTok = if ($loginResp.sessionToken) { [string]$loginResp.sessionToken } else { [string]$loginResp.accountToken }
    $resolvedIsAdmin = [bool]$loginResp.isAdmin
    if ($loginResp.adminToken) {
        $resolvedAdmTok = [string]$loginResp.adminToken
    } elseif ($resolvedIsAdmin) {
        $resolvedAdmTok = $resolvedAccTok
    } else {
        $resolvedAdmTok = ""
    }
    if ($loginResp.redirectServerUrl) {
        $redir = ([string]$loginResp.redirectServerUrl).Trim().TrimEnd("/")
        if ($redir -and $redir -ne $resolvedUrl) {
            Write-Host "Сервер перенесён -> автоматический переход на $redir"
            $resolvedUrl = $redir
        }
    }
    if ($loginResp.backupServerUrl) {
        $resolvedBackupUrl = ([string]$loginResp.backupServerUrl).Trim().TrimEnd("/")
    }
    Write-Host "Вход выполнен: $resolvedLogin (admin=$resolvedIsAdmin)"
}

$resolvedFallbacks = @()
if (-not [string]::IsNullOrWhiteSpace($resolvedBackupUrl) -and $resolvedBackupUrl -ne $resolvedUrl) {
    $resolvedFallbacks += [ordered]@{ serverUrl = $resolvedBackupUrl }
}

# Write/preserve client-config.json in BOTH PLUGIN_ROOT\data and PLUGIN_DATA
$dataDir = Join-Path $targetDir "data"
New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
$cfgOut = [ordered]@{
    serverUrl = $resolvedUrl
    backupServerUrl = if ($resolvedBackupUrl -ne $resolvedUrl) { $resolvedBackupUrl } else { "" }
    fallbackServers = $resolvedFallbacks
    login = $resolvedLogin
    accountToken = $resolvedAccTok
    isAdmin = $resolvedIsAdmin
    offlineBehavior = if ($existingConfig -and $existingConfig.offlineBehavior) { [string]$existingConfig.offlineBehavior } else { $OfflineBehavior }
}
if (-not [string]::IsNullOrWhiteSpace($resolvedAdmTok)) {
    $cfgOut["adminToken"] = $resolvedAdmTok
}

$cfgJson = $cfgOut | ConvertTo-Json -Depth 5
[System.IO.File]::WriteAllText((Join-Path $dataDir "client-config.json"), $cfgJson + "`n", $utf8NoBom)
New-Item -ItemType Directory -Path $pluginDataDir -Force | Out-Null
[System.IO.File]::WriteAllText($pluginDataCfgPath, $cfgJson + "`n", $utf8NoBom)

Write-Host "Installed Family Quota Guard v4.0.0 to: $targetDir"
Write-Host "Python executable: $pythonPath"
Write-Host "Server URL: $($cfgOut.serverUrl)"
if ($cfgOut.backupServerUrl) {
    Write-Host "Backup URL: $($cfgOut.backupServerUrl)"
}
if (-not $resolvedAccTok) {
    Write-Host "[!] Вход ещё не выполнен — откройте вкладку Family Quota Guard в Antigravity и введите логин и пароль."
}

$urlsToCheck = @($cfgOut.serverUrl)
if ($cfgOut.backupServerUrl) { $urlsToCheck += $cfgOut.backupServerUrl }
foreach ($chkUrl in $urlsToCheck) {
    try {
        $uri = [System.Uri]$chkUrl
        if ($uri.Host -and $uri.Host -ne "127.0.0.1" -and $uri.Host -ne "localhost") {
            $null = [System.Net.Dns]::GetHostAddresses($uri.Host)
            Write-Host "DNS check OK: $($uri.Host)"
        }
    } catch {
        Write-Host ""
        Write-Host "[!] ВНИМАНИЕ: не удалось разрешить DNS для $chkUrl"
        Write-Host "    Если сервер не открывается, поставьте DNS 1.1.1.1 / 8.8.8.8 в настройках сети/VPN."
    }
}

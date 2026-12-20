param(
    [string]$ServerUrl = "",
    [string]$FallbackServerUrl = "",
    [string]$AccountToken = "",
    [string]$AdminToken = "",
    [string]$OfflineBehavior = "use_cache",
    [string]$SourceDir = "",
    [switch]$Interactive
)

$ErrorActionPreference = "Stop"
$DefaultCloudUrl = "https://family-quota-guard.b14meequotares.workers.dev"
$DefaultFallbackUrl = "https://family-quota-guard.b14meequota.workers.dev"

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

# Ensure target directory exists (in-place update works even while quota_mcp.py is running)
New-Item -ItemType Directory -Path $targetDir -Force | Out-Null

$itemsToCopy = @("plugin.json", "mcp_config.json", "hooks.json", "README.md", "QUICKSTART_RU.md", "install-easy.bat", "assets", "rules", "skills", "shared", "hooks", "mcp", "scripts")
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
    [string]$existingConfig.serverUrl
} else {
    $DefaultCloudUrl
}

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

if ($Interactive -and [string]::IsNullOrWhiteSpace($resolvedAccTok)) {
    Write-Host ""
    Write-Host "=== Настройка Family Quota Guard ==="
    Write-Host "Сервер по умолчанию: $resolvedUrl"
    $inTok = Read-Host "Введите Account Token участника (fqg_usr_...)"
    if (-not [string]::IsNullOrWhiteSpace($inTok)) {
        $resolvedAccTok = $inTok.Trim()
    }
    if ([string]::IsNullOrWhiteSpace($resolvedAdmTok)) {
        $inAdm = Read-Host "Введите Admin Token (только для ПК администратора, Enter - пропустить)"
        if (-not [string]::IsNullOrWhiteSpace($inAdm)) {
            $resolvedAdmTok = $inAdm.Trim()
        }
    }
}

$resolvedFallbacks = @()
$fbSeen = @{}
function Add-FallbackEntry([object]$Entry) {
    if (-not $Entry) { return }
    if ($Entry -is [string]) {
        $u = $Entry.Trim().TrimEnd("/")
        if ($u -and $u -ne $resolvedUrl -and -not $fbSeen.ContainsKey($u)) {
            $fbSeen[$u] = $true
            $script:resolvedFallbacks += [ordered]@{ serverUrl = $u }
        }
    } elseif ($Entry.serverUrl) {
        $u = ([string]$Entry.serverUrl).Trim().TrimEnd("/")
        if ($u -and $u -ne $resolvedUrl -and -not $fbSeen.ContainsKey($u)) {
            $fbSeen[$u] = $true
            $obj = [ordered]@{ serverUrl = $u }
            if ($Entry.accountToken) { $obj["accountToken"] = [string]$Entry.accountToken }
            if ($Entry.adminToken) { $obj["adminToken"] = [string]$Entry.adminToken }
            $script:resolvedFallbacks += $obj
        }
    }
}
if (-not [string]::IsNullOrWhiteSpace($FallbackServerUrl)) {
    foreach ($part in ($FallbackServerUrl -split "[,;]")) {
        Add-FallbackEntry $part
    }
}
if ($existingConfig -and $existingConfig.fallbackServers) {
    foreach ($fb in $existingConfig.fallbackServers) {
        Add-FallbackEntry $fb
    }
}
Add-FallbackEntry $DefaultFallbackUrl

# Write/preserve client-config.json in BOTH PLUGIN_ROOT\data and PLUGIN_DATA
$dataDir = Join-Path $targetDir "data"
New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
$cfgOut = [ordered]@{
    serverUrl = $resolvedUrl
    fallbackServers = $resolvedFallbacks
    accountToken = $resolvedAccTok
    offlineBehavior = if ($existingConfig -and $existingConfig.offlineBehavior) { [string]$existingConfig.offlineBehavior } else { $OfflineBehavior }
}
if (-not [string]::IsNullOrWhiteSpace($resolvedAdmTok)) {
    $cfgOut["adminToken"] = $resolvedAdmTok
}

$cfgJson = $cfgOut | ConvertTo-Json -Depth 5
[System.IO.File]::WriteAllText((Join-Path $dataDir "client-config.json"), $cfgJson + "`n", $utf8NoBom)
New-Item -ItemType Directory -Path $pluginDataDir -Force | Out-Null
[System.IO.File]::WriteAllText($pluginDataCfgPath, $cfgJson + "`n", $utf8NoBom)

Write-Host "Installed Family Quota Guard plugin to: $targetDir"
Write-Host "Python executable: $pythonPath"
Write-Host "Server URL: $($cfgOut.serverUrl)"
if ($resolvedFallbacks.Count -gt 0) {
    Write-Host "Fallback URL(s): $(($resolvedFallbacks | ForEach-Object { $_.serverUrl }) -join ', ')"
}

$urlsToCheck = @($cfgOut.serverUrl) + @($resolvedFallbacks | ForEach-Object { $_.serverUrl })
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
        Write-Host "    Если сервер не открывается, поставьте DNS 1.1.1.1 / 8.8.8.8 в настройках сети/VPN"
        Write-Host "    или добавьте в C:\Windows\System32\drivers\etc\hosts: 104.21.33.245 $($uri.Host)"
    }
}

param(
    [string]$ServerUrl = "",
    [string]$InviteCode = "",
    [string]$Login = "",
    [string]$Password = "",
    [string]$OfflineBehavior = "use_cache",
    [string]$SourceDir = "",
    [switch]$Interactive
)

$ErrorActionPreference = "Stop"
$DefaultCloudUrl = "https://family-quota-guard.bc1aude4mee.workers.dev"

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
    "install-family-quota-guard.bat", "install-easy.bat", "install-windows.ps1",
    "assets", "rules", "skills", "shared", "hooks", "mcp", "scripts", "sidecars"
)
foreach ($item in $itemsToCopy) {
    $src = Join-Path $SourceDir $item
    if (Test-Path -LiteralPath $src) {
        Copy-Item -LiteralPath $src -Destination $targetDir -Recurse -Force
    }
}

$uiDistSrc = Join-Path $SourceDir "ui\dist"
if (Test-Path -LiteralPath $uiDistSrc) {
    $uiDistDst = Join-Path $targetDir "ui\dist"
    New-Item -ItemType Directory -Path $uiDistDst -Force | Out-Null
    Copy-Item -Path (Join-Path $uiDistSrc "*") -Destination $uiDistDst -Recurse -Force
}

$pythonCandidates = @()
foreach ($cmdName in @("python", "python3")) {
    $found = Get-Command $cmdName -All -ErrorAction SilentlyContinue
    if ($found) { $pythonCandidates += ($found | ForEach-Object { $_.Source }) }
}
$pythonCandidates += (Join-Path $env:LOCALAPPDATA "Python\bin\python.exe")
$pythonPath = $pythonCandidates |
    Where-Object { $_ -and ($_ -notmatch "\\WindowsApps\\") -and (Test-Path -LiteralPath $_) } |
    Select-Object -First 1
if (-not $pythonPath) {
    $pythonPath = if ($pythonCandidates.Count -gt 0) { $pythonCandidates[0] } else { "python" }
}

$utf8NoBom = [System.Text.UTF8Encoding]::new($false)

# Patch python path into mcp_config.json
$mcpCfgPath = Join-Path $targetDir "mcp_config.json"
$mcpCfg = Get-Content -LiteralPath $mcpCfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
$mcpCfg.mcpServers.quota_guard.command = $pythonPath
[System.IO.File]::WriteAllText($mcpCfgPath, ($mcpCfg | ConvertTo-Json -Depth 6) + "`n", $utf8NoBom)

# Patch python path into hooks.json
$hooksCfgPath = Join-Path $targetDir "hooks.json"
$hooksRaw = Get-Content -LiteralPath $hooksCfgPath -Raw -Encoding UTF8
$escapedPy = $pythonPath.Replace("\", "\\")
$hooksRaw = $hooksRaw.Replace('"python hooks\\quota_hook.py', "`"$escapedPy hooks\\quota_hook.py")
[System.IO.File]::WriteAllText($hooksCfgPath, $hooksRaw, $utf8NoBom)

# Patch python path into sidecars\quota_sync\sidecar.json
$sidecarPath = Join-Path $targetDir "sidecars\quota_sync\sidecar.json"
if (Test-Path -LiteralPath $sidecarPath) {
    $scCfg = Get-Content -LiteralPath $sidecarPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $scCfg.command = $pythonPath
    [System.IO.File]::WriteAllText($sidecarPath, ($scCfg | ConvertTo-Json -Depth 5) + "`n", $utf8NoBom)
}

$resolvedUrl = if (-not [string]::IsNullOrWhiteSpace($ServerUrl)) {
    $ServerUrl.TrimEnd("/")
} elseif ($existingConfig -and $existingConfig.serverUrl) {
    ([string]$existingConfig.serverUrl).TrimEnd("/")
} else {
    $DefaultCloudUrl
}

$resolvedLogin = if (-not [string]::IsNullOrWhiteSpace($Login)) {
    $Login.Trim().ToLower()
} elseif ($existingConfig -and $existingConfig.login) {
    ([string]$existingConfig.login).Trim().ToLower()
} else {
    ""
}
$resolvedInvite = $InviteCode.Trim().ToUpper()
$resolvedPassword = $Password
$resolvedAccTok = if ($existingConfig -and $existingConfig.accountToken) { [string]$existingConfig.accountToken } else { "" }
$resolvedAdmTok = if ($existingConfig -and $existingConfig.adminToken) { [string]$existingConfig.adminToken } else { "" }
$resolvedIsAdmin = if ($existingConfig -and $existingConfig.isAdmin) { [bool]$existingConfig.isAdmin } else { $false }

if ($Interactive) {
    Write-Host ""
    Write-Host "=== Family Quota Guard v5.0 Setup ==="
    Write-Host "Server: $resolvedUrl"
    if ($resolvedAccTok) {
        $keep = Read-Host "Keep existing login '$resolvedLogin'? (Y/n)"
        if ($keep -ne "n" -and $keep -ne "N") {
            Write-Host "Keeping existing session."
        } else {
            $resolvedAccTok = ""
            $resolvedAdmTok = ""
            $resolvedIsAdmin = $false
        }
    }
    if (-not $resolvedAccTok) {
        $inCode = Read-Host "Invite code (FQG-XXXX, or press Enter for login+password)"
        if (-not [string]::IsNullOrWhiteSpace($inCode)) {
            $resolvedInvite = $inCode.Trim().ToUpper()
        } else {
            $inLogin = Read-Host "Login"
            if (-not [string]::IsNullOrWhiteSpace($inLogin)) {
                $resolvedLogin = $inLogin.Trim().ToLower()
                $secPw = Read-Host "Password" -AsSecureString
                $resolvedPassword = ConvertFrom-SecureStringPlain $secPw
            }
        }
    }
}

$loginPayload = $null
if (-not [string]::IsNullOrWhiteSpace($resolvedInvite)) {
    $loginPayload = @{ inviteCode = $resolvedInvite } | ConvertTo-Json -Compress
} elseif (-not [string]::IsNullOrWhiteSpace($resolvedLogin) -and -not [string]::IsNullOrWhiteSpace($resolvedPassword)) {
    $loginPayload = @{ login = $resolvedLogin; password = $resolvedPassword } | ConvertTo-Json -Compress
}

if ($loginPayload) {
    $headers = @{ "Content-Type" = "application/json"; "User-Agent" = "FamilyQuotaGuard/5.0.0" }
    $r = Invoke-RestMethod -Uri "$resolvedUrl/api/v5/auth/login" -Method Post -Headers $headers -Body $loginPayload -TimeoutSec 12
    if (-not $r -or -not $r.sessionToken) {
        throw "Login failed."
    }
    $resolvedAccTok = [string]$r.sessionToken
    $resolvedLogin = [string]$r.login
    $resolvedIsAdmin = [bool]$r.isAdmin
    $resolvedAdmTok = if ($resolvedIsAdmin) { $resolvedAccTok } else { "" }
    Write-Host "Signed in as: $resolvedLogin (admin=$resolvedIsAdmin)"
}

$dataDir = Join-Path $targetDir "data"
New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
New-Item -ItemType Directory -Path $pluginDataDir -Force | Out-Null

$cfgOut = [ordered]@{
    serverUrl = $resolvedUrl
    login = $resolvedLogin
    accountToken = $resolvedAccTok
    isAdmin = $resolvedIsAdmin
    offlineBehavior = if ($existingConfig -and $existingConfig.offlineBehavior) { [string]$existingConfig.offlineBehavior } else { $OfflineBehavior }
    autoUpdate = $true
}
if (-not [string]::IsNullOrWhiteSpace($resolvedAdmTok)) {
    $cfgOut["adminToken"] = $resolvedAdmTok
}
$cfgJson = ($cfgOut | ConvertTo-Json -Depth 5) + "`n"
[System.IO.File]::WriteAllText((Join-Path $dataDir "client-config.json"), $cfgJson, $utf8NoBom)
[System.IO.File]::WriteAllText($pluginDataCfgPath, $cfgJson, $utf8NoBom)

Write-Host ""
Write-Host "Installed Family Quota Guard v5.0.0 to: $targetDir"
Write-Host "Python executable: $pythonPath"
Write-Host "Server URL: $resolvedUrl"
if (-not $resolvedAccTok) {
    Write-Host "[!] Not signed in yet - open Family Quota Guard in Antigravity and enter your FQG-XXXX code."
}
Write-Host "Restart Antigravity App to activate the live sync sidecar and panel."

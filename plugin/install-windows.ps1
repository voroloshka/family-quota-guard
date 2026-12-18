param(
    [string]$ServerUrl = "",
    [string]$AccountToken = "",
    [string]$AdminToken = "",
    [string]$OfflineBehavior = "use_cache",
    [string]$SourceDir = ""
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($SourceDir)) {
    $SourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
}
if (-not (Test-Path -LiteralPath (Join-Path $SourceDir "plugin.json"))) {
    throw "plugin.json not found in $SourceDir"
}

$pluginsRoot = Join-Path $env:USERPROFILE ".gemini\config\plugins"
$targetDir = Join-Path $pluginsRoot "family-quota-guard"
New-Item -ItemType Directory -Path $pluginsRoot -Force | Out-Null

# Preserve existing client-config.json if present
$existingConfig = $null
$existingConfigPath = Join-Path $targetDir "data\client-config.json"
if (Test-Path -LiteralPath $existingConfigPath) {
    try {
        $existingConfig = Get-Content -LiteralPath $existingConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        $existingConfig = $null
    }
}

# Ensure target directory exists (in-place update works even while quota_mcp.py is running)
New-Item -ItemType Directory -Path $targetDir -Force | Out-Null

$itemsToCopy = @("plugin.json", "mcp_config.json", "hooks.json", "README.md", "assets", "rules", "skills", "shared", "hooks", "mcp")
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

# Resolve python.exe path so GUI processes always find Python 3.11+
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
$pythonPath = if ($pythonCmd) { $pythonCmd.Source } else { "python" }

$mcpCfgPath = Join-Path $targetDir "mcp_config.json"
$mcpCfg = Get-Content -LiteralPath $mcpCfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
$mcpCfg.mcpServers.quota_guard.command = $pythonPath
$mcpCfg | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $mcpCfgPath -Encoding UTF8

$hooksCfgPath = Join-Path $targetDir "hooks.json"
$hooksRaw = Get-Content -LiteralPath $hooksCfgPath -Raw -Encoding UTF8
$escapedPy = $pythonPath.Replace("\", "\\")
$hooksRaw = $hooksRaw.Replace('"python hooks\\quota_hook.py', "`"$escapedPy hooks\\quota_hook.py")
Set-Content -LiteralPath $hooksCfgPath -Value $hooksRaw -Encoding UTF8

# Write/preserve client-config.json
$dataDir = Join-Path $targetDir "data"
New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
$cfgOut = [ordered]@{
    serverUrl = if (-not [string]::IsNullOrWhiteSpace($ServerUrl)) { $ServerUrl.TrimEnd("/") } elseif ($existingConfig -and $existingConfig.serverUrl) { [string]$existingConfig.serverUrl } else { "http://127.0.0.1:8787" }
    accountToken = if (-not [string]::IsNullOrWhiteSpace($AccountToken)) { $AccountToken.Trim() } elseif ($existingConfig -and $existingConfig.accountToken) { [string]$existingConfig.accountToken } else { "" }
    offlineBehavior = if ($existingConfig -and $existingConfig.offlineBehavior) { [string]$existingConfig.offlineBehavior } else { $OfflineBehavior }
}
if (-not [string]::IsNullOrWhiteSpace($AdminToken)) {
    $cfgOut["adminToken"] = $AdminToken.Trim()
} elseif ($existingConfig -and $existingConfig.adminToken) {
    $cfgOut["adminToken"] = [string]$existingConfig.adminToken
}

$cfgJson = $cfgOut | ConvertTo-Json -Depth 4
[System.IO.File]::WriteAllText((Join-Path $dataDir "client-config.json"), $cfgJson + "`n", [System.Text.UTF8Encoding]::new($false))

Write-Host "Installed Family Quota Guard plugin to: $targetDir"
Write-Host "Python executable: $pythonPath"
Write-Host "Server URL: $($cfgOut.serverUrl)"

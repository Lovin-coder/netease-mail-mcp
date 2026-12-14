[CmdletBinding()]
param([string]$CodexPath)

$ErrorActionPreference = 'Stop'
$appDir = Join-Path $env:LOCALAPPDATA 'CodexMail163'
$venv = Join-Path $appDir 'venv'
$python = Join-Path $venv 'Scripts\python.exe'
$entry = Join-Path $appDir 'server.py'

if (-not $CodexPath -and (Get-Command Get-AppxPackage -ErrorAction SilentlyContinue)) {
    $desktop = Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1
    if ($desktop) { $CodexPath = Join-Path $desktop.InstallLocation 'app\resources\codex.exe' }
}
if (-not $CodexPath) { $CodexPath = (Get-Command codex -ErrorAction Stop).Source }

$existing = & $CodexPath mcp get netease-mail-mcp --json 2>$null
if ($LASTEXITCODE -eq 0) {
    $config = $existing | ConvertFrom-Json
    if (($config.transport.command -ne $python) -or ($entry -notin $config.transport.args)) {
        throw 'A different MCP server already uses the netease-mail-mcp name. No changes were made.'
    }
}
if (-not (Test-Path -LiteralPath $python)) {
    python -m venv $venv
    if ($LASTEXITCODE) { throw 'Python venv creation failed.' }
}
& $python -E -s -m pip install --disable-pip-version-check --only-binary=:all: -q -r (Join-Path $PSScriptRoot 'requirements.txt')
if ($LASTEXITCODE) { throw 'Dependency installation failed.' }
& $python -E -s -m pip check
if ($LASTEXITCODE) { throw 'Dependency check failed.' }
& $python -E -s -X utf8 -m unittest discover -s $PSScriptRoot
if ($LASTEXITCODE) { throw 'Offline tests failed.' }

foreach ($file in 'mailbox163.py', 'credentials.py', 'mail_content.py', 'authorize.py', 'confirm_send.py',
                  'history.py', 'outbound.py', 'replies.py', 'server.py') {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $appDir -Force
}
$settings = Join-Path $appDir 'settings.json'
if (-not (Test-Path -LiteralPath $settings)) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'settings.json') -Destination $appDir
}
if (-not $existing) {
    & $CodexPath mcp add netease-mail-mcp -- $python -E -s -X utf8 $entry
    if ($LASTEXITCODE) { throw 'Codex registration failed.' }
    # Leave enough time for the human preview and the paced, individual SMTP deliveries.
    $homeDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
    $toml = Join-Path $homeDir 'config.toml'
    $content = [IO.File]::ReadAllText($toml)
    $pattern = '(?m)^\[mcp_servers\.netease-mail-mcp\]\r?\n'
    if ([regex]::Matches($content, $pattern).Count -ne 1) { throw 'Cannot locate the new server section.' }
    $updated = [regex]::Replace($content, $pattern, ('$0' + "tool_timeout_sec = 1200" + [Environment]::NewLine))
    $tmp = Join-Path $homeDir ([IO.Path]::GetRandomFileName())
    [IO.File]::WriteAllText($tmp, $updated, [Text.UTF8Encoding]::new($false))
    if ([IO.File]::ReadAllText($toml) -cne $content) { throw 'Codex configuration changed during install.' }
    [IO.File]::Move($tmp, $toml, $true)
}
& $CodexPath mcp get netease-mail-mcp
if ($LASTEXITCODE) { throw 'Codex registration check failed.' }

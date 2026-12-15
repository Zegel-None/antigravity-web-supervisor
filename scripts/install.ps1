param(
  [string]$ExtensionDir = "",
  [switch]$InstallDeps,
  [switch]$InstallSkills,
  [switch]$PatchExtension,
  [switch]$RunTests
)

$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$RepoSlash = $RepoRoot.Replace('\', '/')
$GeminiConfigDir = Join-Path $env:USERPROFILE '.gemini\config'
$SkillsDestRoot = Join-Path $GeminiConfigDir 'skills'

if (-not ($InstallDeps -or $InstallSkills -or $PatchExtension -or $RunTests)) {
  $InstallDeps = $true
  $InstallSkills = $true
  $RunTests = $true
  if (-not [string]::IsNullOrWhiteSpace($ExtensionDir)) { $PatchExtension = $true }
}

Write-Host "=== Antigravity Web Supervisor Installer ===" -ForegroundColor Cyan
Write-Host "Repo: $RepoRoot"

if ($InstallDeps) {
  Write-Host "`n[1/4] Installing Python dependencies (requirements.txt)..." -ForegroundColor Yellow
  python -m pip install -r (Join-Path $RepoRoot 'requirements.txt')
}

if ($InstallSkills) {
  Write-Host "`n[2/4] Installing Antigravity Skills to $SkillsDestRoot..." -ForegroundColor Yellow
  foreach ($skillName in @('web-worker-supervisor', 'web-orch', 'web-channel-supervisor')) {
    $src = Join-Path $RepoRoot "skills\$skillName\SKILL.md"
    $dstDir = Join-Path $SkillsDestRoot $skillName
    New-Item -ItemType Directory -Force -Path $dstDir | Out-Null
    $content = Get-Content $src -Raw -Encoding UTF8
    $content = $content.Replace('<path-to-antigravity-web-supervisor>', $RepoRoot)
    [System.IO.File]::WriteAllText((Join-Path $dstDir 'SKILL.md'), $content, $utf8NoBom)
    Write-Host "  Installed skill: $skillName" -ForegroundColor Green
  }
}

if ($PatchExtension) {
  if ([string]::IsNullOrWhiteSpace($ExtensionDir)) {
    throw 'Pass -ExtensionDir "<path-to-unpacked-MCP-SuperAssistant-G-v0.3.0>" when using -PatchExtension.'
  }
  Write-Host "`n[3/4] Patching MCP-SuperAssistant-G at $ExtensionDir..." -ForegroundColor Yellow
  node (Join-Path $RepoRoot 'extension\patch_extension.mjs') --ext-dir $ExtensionDir
}

if ($RunTests) {
  Write-Host "`n[4/4] Running automated tests..." -ForegroundColor Yellow
  python (Join-Path $RepoRoot 'tests\test_orchestrator_guard.py')
  python (Join-Path $RepoRoot 'tests\test_watch_worker.py')
  python (Join-Path $RepoRoot 'tests\test_direct_mcp.py')
  python (Join-Path $RepoRoot 'tests\test_model_selection.py')
  if (-not [string]::IsNullOrWhiteSpace($ExtensionDir)) {
    node (Join-Path $RepoRoot 'tests\test_supervisor_bridge.mjs') --ext-dir $ExtensionDir
  } else {
    Write-Host "  Skipped extension VM tests (pass -ExtensionDir to run test_supervisor_bridge.mjs)." -ForegroundColor DarkGray
  }
}

Write-Host "`n=== Next: Merge these entries into your Antigravity config ===" -ForegroundColor Cyan
Write-Host "1) Add to $GeminiConfigDir\mcp_config.json (under mcpServers):" -ForegroundColor White
Write-Host @"
  "web-supervisor": {
    "command": "python",
    "args": ["$RepoSlash/mcp/supervisor_mcp.py"]
  }
"@

Write-Host "`n2) Optional 0%-coding Orchestrator Lock - merge into $GeminiConfigDir\hooks.json:" -ForegroundColor White
$hooksExample = (Get-Content (Join-Path $RepoRoot 'config\hooks.example.json') -Raw -Encoding UTF8).Replace('<PATH_TO_REPO>', $RepoSlash)
Write-Host $hooksExample

Write-Host "`n3) Start the loopback bridge (127.0.0.1:17755):" -ForegroundColor White
Write-Host "   - With WebCodex proxy: point proxy config to $RepoSlash/bridge/server.py"
Write-Host "   - Standalone bridge only: python `"$RepoRoot\bridge\server.py`" --bridge-only"

Write-Host "`n4) Optional direct browser MCP channel (Gemini <-> AI Studio Build):" -ForegroundColor White
Write-Host "   python `"$RepoRoot\scripts\enable_direct_mcp.py`" --config <MCP-SuperAssistant-proxy-config>"
Write-Host "   Restart the proxy once, then see docs\DIRECT_MCP_CHANNEL.md." -ForegroundColor DarkGray
Write-Host "`nDone." -ForegroundColor Green

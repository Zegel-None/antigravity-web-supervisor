param(
  [string]$ExtensionDir = "",
  [ValidateSet("antigravity", "dsh", "all")]
  [string]$Target = "antigravity",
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
$HomeDir = if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) { $env:USERPROFILE } else { $HOME }
$GeminiConfigDir = Join-Path $HomeDir '.gemini\config'
$AntigravitySkillsRoot = Join-Path $GeminiConfigDir 'skills'
$DshSkillsRoot = Join-Path $HomeDir '.dsh\skills'

function Invoke-Checked([string]$Exe, [string[]]$ArgList) {
  & $Exe @ArgList
  if ($LASTEXITCODE -ne 0) {
    throw "Command failed with exit code ${LASTEXITCODE}: $Exe $($ArgList -join ' ')"
  }
}

if (-not ($InstallDeps -or $InstallSkills -or $PatchExtension -or $RunTests)) {
  $InstallDeps = $true
  $InstallSkills = $true
  $RunTests = $true
  if (-not [string]::IsNullOrWhiteSpace($ExtensionDir)) { $PatchExtension = $true }
}

Write-Host "=== Antigravity Web Supervisor Installer (Unified Dual-Mode) ===" -ForegroundColor Cyan
Write-Host "Repo:   $RepoRoot"
Write-Host "Target: $Target"

if ($InstallDeps) {
  Write-Host "`n[1/4] Installing Python dependencies (requirements.txt)..." -ForegroundColor Yellow
  Invoke-Checked 'python' @('-m', 'pip', 'install', '-r', (Join-Path $RepoRoot 'requirements.txt'))
}

function Install-SkillFile([string]$skillName, [string]$destRoot) {
  $src = Join-Path $RepoRoot "skills\$skillName\SKILL.md"
  $dstDir = Join-Path $destRoot $skillName
  New-Item -ItemType Directory -Force -Path $dstDir | Out-Null
  $content = Get-Content $src -Raw -Encoding UTF8
  $content = $content.Replace('<REPO_ROOT>', $RepoRoot).Replace('<path-to-antigravity-web-supervisor>', $RepoRoot)
  [System.IO.File]::WriteAllText((Join-Path $dstDir 'SKILL.md'), $content, $utf8NoBom)
  Write-Host "  Installed skill: $skillName -> $dstDir" -ForegroundColor Green
}

if ($InstallSkills) {
  if ($Target -in @('antigravity', 'all')) {
    Write-Host "`n[2/4] Installing Antigravity Skills to $AntigravitySkillsRoot..." -ForegroundColor Yellow
    foreach ($skillName in @('web-supervisor', 'web-orch')) {
      Install-SkillFile $skillName $AntigravitySkillsRoot
    }
  }
  if ($Target -in @('dsh', 'all')) {
    Write-Host "`n[2/4] Installing unified DSH Skill to $DshSkillsRoot..." -ForegroundColor Yellow
    Install-SkillFile 'web-supervisor' $DshSkillsRoot
  }
}

if ($PatchExtension) {
  if ([string]::IsNullOrWhiteSpace($ExtensionDir)) {
    throw 'Pass -ExtensionDir "<path-to-unpacked-MCP-SuperAssistant-G-v0.3.0>" when using -PatchExtension.'
  }
  Write-Host "`n[3/4] Patching MCP-SuperAssistant-G at $ExtensionDir..." -ForegroundColor Yellow
  Invoke-Checked 'node' @((Join-Path $RepoRoot 'extension\patch_extension.mjs'), '--ext-dir', $ExtensionDir)
}

if ($RunTests) {
  Write-Host "`n[4/4] Running automated tests..." -ForegroundColor Yellow
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_mode_state.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_orchestrator_guard.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_watch_worker.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_direct_mcp.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_model_selection.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_governance_store.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_governance_probe.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_governance_verifier.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_governance_optimizations.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_quota_policy.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_quota_optimization.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_token_ledger.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_clash_region_failover.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_channel_pool.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_cdp_observer.py'))
  Invoke-Checked 'python' @((Join-Path $RepoRoot 'tests\test_openai_compat_adapter.py'))
  Invoke-Checked 'node' @((Join-Path $RepoRoot 'tests\test_extension_net_tap.mjs'))
  if (-not [string]::IsNullOrWhiteSpace($ExtensionDir)) {
    Invoke-Checked 'node' @((Join-Path $RepoRoot 'tests\test_supervisor_bridge.mjs'), '--ext-dir', $ExtensionDir)
  } else {
    Write-Host "  Skipped extension VM tests (pass -ExtensionDir to run test_supervisor_bridge.mjs)." -ForegroundColor DarkGray
  }
}

Write-Host "`n=== Next: Single-Source Configuration ===" -ForegroundColor Cyan
Write-Host "1) Point ALL hosts (Antigravity mcp_config.json / DSH cordis.patch.yml / Codex) to:" -ForegroundColor White
Write-Host "   $RepoSlash/mcp/supervisor_mcp.py"
Write-Host "`n2) Register browser proxy once (sets WEB_SUPERVISOR_CALLER=browser):" -ForegroundColor White
Write-Host "   python `"$RepoRoot\scripts\enable_direct_mcp.py`" --config <MCP-SuperAssistant-proxy-config>"
Write-Host "`n3) Switch modes anytime with ZERO restarts:" -ForegroundColor White
Write-Host "   web_intervene(action='set_mode', mode='direct'|'host', director_tab_id=..., worker_tab_id=..., handoff_path=...)"
Write-Host "`nDone." -ForegroundColor Green

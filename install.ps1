# irm hutch.abu.rocks/ps1 | iex
#
# Installs hutch into its own virtualenv on Windows, finds or offers Google
# Chrome, runs doctor, and offers to wire hutch's MCP server into the agent
# clients it finds. Safe to re-run: it upgrades in place.
#
# env:
#   HUTCH_REF     branch/tag to install (default master)
#   HUTCH_EXTRAS  pip extras (default all = mcp + patchright)
#   HUTCH_HOME    install root (default $HOME\.hutch)
#   HUTCH_BIN     where the hutch/hutch-mcp shims go (default $HOME\.local\bin)
#   HUTCH_SRC     package source (default the github tarball for HUTCH_REF)
#   HUTCH_YES=1   answer yes to every prompt
#   HUTCH_NO_CHROME=1   never install Chrome, just report

$ErrorActionPreference = 'Stop'

function Step($m) { Write-Host "`n==> $m" -ForegroundColor Cyan }
function Note($m) { Write-Host "    $m" }
function Warn($m) { Write-Host "    ! $m" -ForegroundColor Yellow }
function Have($c) { return [bool](Get-Command $c -ErrorAction SilentlyContinue) }
function Ask($m) {
    if ($env:HUTCH_YES -eq '1') { return $true }
    $a = Read-Host "    $m [Y/n]"
    return ($a -eq '' -or $a -match '^[Yy]')
}

$ref    = if ($env:HUTCH_REF)    { $env:HUTCH_REF }    else { 'master' }
$extras = if ($env:HUTCH_EXTRAS) { $env:HUTCH_EXTRAS } else { 'all' }
$home_  = if ($env:HUTCH_HOME)   { $env:HUTCH_HOME }   else { Join-Path $HOME '.hutch' }
$bin    = if ($env:HUTCH_BIN)    { $env:HUTCH_BIN }    else { Join-Path $HOME '.local\bin' }
$src    = if ($env:HUTCH_SRC)    { $env:HUTCH_SRC }    else { "https://github.com/AbuCTF/Hutch/archive/$ref.tar.gz" }
$venv   = Join-Path $home_ 'venv'
$py     = Join-Path $venv 'Scripts\python.exe'

# uninstall:  $env:HUTCH_UNINSTALL=1; irm hutch.abu.rocks/ps1 | iex   (or: .\install.ps1 uninstall)
if ($env:HUTCH_UNINSTALL -eq '1' -or $args[0] -eq 'uninstall') {
    Step 'uninstall'
    Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $bin 'hutch.cmd'), (Join-Path $bin 'hutch-mcp.cmd')
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $home_
    Note "removed $home_ and the hutch shims in $bin"
    Note "MCP client entries, if you added any, remain - remove the 'hutch' entry from:"
    Note "  Claude Code:  claude mcp remove --scope user hutch"
    Note "  Codex ~\.codex\config.toml, Cursor ~\.cursor\mcp.json, VS Code / Claude Desktop configs"
    return
}

Step 'machine'
Note "Windows $([Environment]::OSVersion.Version) $env:PROCESSOR_ARCHITECTURE"

Step 'python'
if (Have uv) {
    Note "uv $((uv --version) -split ' ' | Select-Object -Last 1)"
    if (-not (Test-Path $py)) { uv venv $venv | Out-Null }
    Write-Host "installing hutch[$extras] ($ref) with uv" -ForegroundColor White
    uv pip install --python $py --upgrade "hutch[$extras] @ $src"
} else {
    $sys = $null
    foreach ($c in 'py','python','python3') {
        if (Have $c) {
            $ok = & $c -c 'import sys; print(1 if sys.version_info >= (3,10) else 0)' 2>$null
            if ($ok -eq '1') { $sys = $c; break }
        }
    }
    if (-not $sys) { throw 'python 3.10+ not found. Install it from https://python.org or install uv (https://astral.sh/uv).' }
    if (-not (Test-Path $py)) { & $sys -m venv $venv }
    Write-Host "installing hutch[$extras] ($ref) with pip" -ForegroundColor White
    & $py -m pip install -q --upgrade pip
    & $py -m pip install -q --upgrade "hutch[$extras] @ $src"
}

# shims on PATH, so `hutch` works in any shell without exposing the whole venv
New-Item -ItemType Directory -Force -Path $bin | Out-Null
"@echo off`r`n`"$venv\Scripts\hutch.exe`" %*"     | Set-Content -Encoding ASCII (Join-Path $bin 'hutch.cmd')
"@echo off`r`n`"$venv\Scripts\hutch-mcp.exe`" %*" | Set-Content -Encoding ASCII (Join-Path $bin 'hutch-mcp.cmd')
Note "shims -> $bin"

Step 'chrome'
$chrome = (& $py -c "from hutch import browser`ntry: print(browser.find_executable('chrome'))`nexcept Exception: pass") 2>$null
if ($chrome) {
    Note "found Google Chrome: $chrome"
} elseif ($env:HUTCH_NO_CHROME -eq '1') {
    Warn 'Google Chrome not found (install it for the real-browser default; --browser chromium otherwise)'
} else {
    Warn 'Google Chrome not found - hutch drives real Chrome by default'
    $installed = $false
    if (Ask 'install Google Chrome now?') {
        try { & $py -m playwright install chrome; $installed = $true }
        catch {
            if (Have winget) { try { winget install -e --id Google.Chrome --silent; $installed = $true } catch { Warn 'winget install failed' } }
        }
    }
    if (-not $installed) {
        Note 'no Chrome yet - fetching the bundled Chromium so hutch works now (use --browser chromium)'
        try { & $py -m playwright install chromium --no-shell | Out-Null } catch {}
    }
}

Step 'doctor'
try { & $venv\Scripts\hutch.exe doctor } catch {}

Step 'agent clients'
$hutch = Join-Path $venv 'Scripts\hutch.exe'
& $hutch mcp install --help *> $null
if ($LASTEXITCODE -eq 0) {
    $detected = (& $hutch mcp install --list 2>$null) | Where-Object { $_ }
    if (-not $detected) {
        Note 'no agent clients detected (Claude Code, Codex, Cursor, VS Code, Claude Desktop)'
        Note 'later: hutch mcp install --client claude   (or --all)'
    } else {
        Note "found: $($detected -join ' ')"
        foreach ($client in $detected) {
            if (Ask "wire hutch into $client?") {
                & $hutch mcp install --client $client | ForEach-Object { Note $_ }
            } else { Note "skip $client (later: hutch mcp install --client $client)" }
        }
    }
} else {
    Note "this hutch has no 'mcp install' yet - add the server by hand:"
    Note "  Claude Code:  claude mcp add --scope user hutch -- $venv\Scripts\hutch-mcp.exe"
    Note "  Codex:        add [mcp_servers.hutch] command=`"$venv\Scripts\hutch-mcp.exe`" to ~\.codex\config.toml"
}

Step 'done'
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if ($userPath -notlike "*$bin*") {
    [Environment]::SetEnvironmentVariable('Path', "$bin;$userPath", 'User')
    $env:Path = "$bin;$env:Path"
    Note "added $bin to your PATH (open a new terminal to pick it up)"
}
Note 'try it:  hutch create hello --url https://example.com'
Note 'then:    hutch screenshot hello shot.png'

# Installs Hutch on Windows, or updates it:
#
#   irm https://hutch.abu.rocks/ps1 | iex
#
# The program goes into ~\.hutch, with a Python of its own. No administrator rights are needed. A new version is
# tried beside the current one before it takes over, so a failed update changes nothing. `hutch setup` runs at
# the end and asks before it touches anything else: Chrome, your PATH, your agents.
#
#   $env:HUTCH_REF = 'v0.47.20'    this version, or a branch such as master (default: the latest release)
#   $env:HUTCH_YES = '1'           answer yes to every question
#   $env:HUTCH_NO_CHROME = '1'     don't offer to install Chrome
#   $env:HUTCH_HOME                folder for the program (default ~\.hutch)
#   $env:HUTCH_EXTRAS              optional parts: all (default), none, or a list such as mcp,patchright
#   $env:HUTCH_SRC                 install this file or address instead of a release
#   $env:HUTCH_RELEASES            fetch releases from here instead of GitHub
#   $env:HUTCH_UNINSTALL = '1'     remove Hutch; your profiles stay

# All of it runs in a block of its own, so that `irm | iex` leaves nothing behind in the person's window, and
# nothing here says `exit`, which would close that window. This file is plain ASCII: Windows PowerShell reads
# a download without a byte order mark in an old codepage.
& {
param($Action)
$hutch = @{ code = 0 }  # a table, because the block below can change what is in it but not a variable out here
& {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'  # drawing the progress bar makes a download many times slower
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    $repo = 'https://github.com/AbuCTF/Hutch'
    function Setting($name, $default) {
        $value = [Environment]::GetEnvironmentVariable($name)
        if ($value) { $value } else { $default }
    }
    $releases = Setting 'HUTCH_RELEASES' "$repo/releases"
    $root = [IO.Path]::GetFullPath((Setting 'HUTCH_HOME' (Join-Path $HOME '.hutch')))
    $extras = Setting 'HUTCH_EXTRAS' 'all'
    $ref = Setting 'HUTCH_REF' ''
    $changed = 'HUTCH_HOME', 'UV_SYSTEM_CERTS', 'UV_NO_PROGRESS', 'UV_PYTHON_INSTALL_DIR', 'UV_CACHE_DIR', 'UV_PYTHON_PREFERENCE'
    $theirs = @{}
    foreach ($name in $changed) { $theirs[$name] = [Environment]::GetEnvironmentVariable($name) }
    function Restore-Settings {
        foreach ($name in $changed) {
            if ($null -eq $theirs[$name]) { Remove-Item "Env:$name" -ErrorAction SilentlyContinue }
            else { Set-Item "Env:$name" $theirs[$name] }
        }
    }
    $yes = $env:HUTCH_YES -eq '1'
    $updating = $env:HUTCH_UPDATE -eq '1'
    $venv = Join-Path $root 'venv'
    $log = Join-Path $root 'logs\install.log'
    $done = [string][char]0x221A
    $person = [Environment]::UserInteractive -and -not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected

    function Short($path) { if ($path.StartsWith("$HOME\")) { '~' + $path.Substring($HOME.Length) } else { $path } }
    function Good($text, $detail) {
        Write-Host "  $done" -ForegroundColor Green -NoNewline
        Write-Host " $text" -NoNewline
        Write-Host "  $detail" -ForegroundColor DarkGray
    }
    function Stop-Install($text, $hint) {
        $e = New-Object System.Exception $text
        if ($hint) { $e.Data['hint'] = $hint }
        throw $e
    }
    function Sha256($file) {
        # Get-FileHash is missing in a Windows PowerShell that was started from PowerShell 7
        $stream = [IO.File]::OpenRead($file)
        try { -join ([Security.Cryptography.SHA256]::Create().ComputeHash($stream) | ForEach-Object { $_.ToString('x2') }) }
        finally { $stream.Dispose() }
    }
    function Fetch($url, $file) { Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $file -TimeoutSec 600 }
    function Quoted($value) {
        # one argument for a Windows command line: backslashes before a quote are doubled
        if ($value -match '^[^\s"]+$') { return $value }
        '"' + (($value -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
    }

    # Run a program with its output in the log, and show that something happens
    function Work($label, $program, [string[]]$arguments) {
        Add-Content -Encoding UTF8 $log "`n== $label"
        $start = New-Object System.Diagnostics.ProcessStartInfo
        $start.FileName = $program
        $start.Arguments = ($arguments | ForEach-Object { Quoted $_ }) -join ' '
        $start.WorkingDirectory = $root
        $start.UseShellExecute = $false
        $start.CreateNoWindow = $true
        $start.RedirectStandardOutput = $true
        $start.RedirectStandardError = $true
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $process = [Diagnostics.Process]::Start($start)
        $out = $process.StandardOutput.ReadToEndAsync()
        $err = $process.StandardError.ReadToEndAsync()
        try {
            $turn = 0
            while (-not $process.WaitForExit(120)) {
                if (-not $person) { continue }
                $seconds = [int]$clock.Elapsed.TotalSeconds
                Write-Host ("`r  {0} {1}{2}   " -f '-\|/'[$turn++ % 4], $label, $(if ($seconds -ge 3) { "  $seconds s" })) -NoNewline
            }
        } finally {
            if (-not $process.HasExited) { $process.Kill() }  # Ctrl+C
            if ($person) { Write-Host ("`r" + ' ' * ($label.Length + 16) + "`r") -NoNewline }
        }
        Add-Content -Encoding UTF8 $log ($out.Result + $err.Result)
        $process.ExitCode -eq 0
    }

    function Stop-Failed($what) {
        $text = Get-Content -Raw -Encoding UTF8 $log
        $stays = if ($before) { " Hutch $before stays as it was." }
        if ($text -match 'not enough space|no space left|os error 112') {
            Stop-Install 'the disk is full' "Hutch needs about 1.5 GB while it installs.$stays"
        } elseif ($text -match 'dns error|error sending request|connection (refused|reset)|timed out|tcp connect') {
            Stop-Install "a download didn't get through" "Check that this computer reaches github.com and pypi.org, then try again.$stays"
        } elseif (-not $version -and $text -match '404 Not Found') {
            Stop-Install "there is no version or branch called $ref" "$repo/releases lists the versions.$stays"
        }
        ($text -split "`r?`n" | Where-Object { $_.Trim() } | Select-Object -Last 6) | ForEach-Object { Write-Host "    $_" }
        Write-Host ''
        Stop-Install $what "The whole log is in $(Short $log).$stays"
    }

    function Stop-Checksum($url) {
        Stop-Install "the download doesn't match its checksum, so it was thrown away" "Try again. If it repeats, report it at $repo/issues : $url"
    }

    # ---------------------------------------------------------------- uninstall
    if ($env:HUTCH_UNINSTALL -eq '1' -or $Action -eq 'uninstall') {
        $env:HUTCH_HOME = $root
        if (Test-Path (Join-Path $venv 'Lib\site-packages\hutch\install.py')) {
            $arguments = @('uninstall') + $(if ($yes) { '--yes' })
            try { & (Join-Path $venv 'Scripts\hutch.exe') @arguments } finally { Restore-Settings }
            $hutch.code = $LASTEXITCODE
            return
        }
        foreach ($name in 'hutch.cmd', 'hutch-mcp.cmd') {
            Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $HOME ".local\bin\$name")
        }
        if (Test-Path $venv) { cmd /c rmdir /s /q $venv }
        foreach ($name in 'versions', 'uv', 'python', 'logs') {
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $root $name)
        }
        Write-Host 'Hutch is removed.'
        if (Test-Path $root) {
            if (Get-ChildItem -Force $root) { Write-Host "Your profiles, secrets and settings are still in $(Short $root)." } else { Remove-Item $root }
        }
        Write-Host "If an agent uses it, take the hutch entry out of the agent's settings, for example:"
        Write-Host '  claude mcp remove --scope user hutch'
        return
    }

    $tmp = Join-Path ([IO.Path]::GetTempPath()) ('hutch-' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
    $lock = $null; $dir = $null; $before = $null; $version = $null
    try {
        if (-not [Environment]::Is64BitOperatingSystem) { Stop-Install 'Hutch needs a 64-bit Windows' }
        New-Item -ItemType Directory -Force $tmp | Out-Null

        # ------------------------------------------------------------ which version
        if ($extras -in 'none', '') { $package = 'hutch' } else { $package = "hutch[$extras]" }
        $wheel = $null
        if ($env:HUTCH_SRC) {
            $source = $env:HUTCH_SRC
            if (Test-Path $source) { $source = ([Uri](Resolve-Path $source).ProviderPath).AbsoluteUri }
            $name = if ($ref) { $ref } else { 'local' }
        } else {
            if ($ref -match '^\d+\.\d') { $ref = "v$ref" }
            $folder = if (-not $ref -or $ref -eq 'latest') { "$releases/latest/download" } elseif ($ref -match '^v\d') { "$releases/download/$ref" }
            $sums = ''
            $why = ''
            if ($folder) {
                try { Fetch "$folder/SHA256SUMS" "$tmp\sums"; $sums = Get-Content -Raw "$tmp\sums" } catch { $why = $_.Exception.Message }
            }
            $wheels = @($sums -split '\r?\n' | Where-Object { $_ -cmatch '\.whl' })
            if ($wheels.Count -eq 1 -and $wheels[0] -cmatch '^([0-9a-f]{64})[ \t]+(hutch-([0-9]+\.[0-9]+\.[0-9]+)-py3-none-any\.whl)$') {
                $expected = $Matches[1]; $wheel = $Matches[2]; $version = $Matches[3]
                if ($ref -and $ref -ne 'latest' -and $ref -ne "v$version") {
                    Stop-Install "release metadata does not match $ref" 'Check the version and release source.'
                }
                $name = $version
                $source = "$releases/download/v$version/$wheel"
            } elseif (-not $ref -or $ref -eq 'latest') {
                Stop-Install "the latest version can't be fetched: $why" 'Check that this computer reaches github.com, then try again.'
            } elseif ($folder) {
                Stop-Install "release metadata for $ref is missing or invalid" 'Check the version and connection, then try again.'
            } else {
                $name = $ref -replace '^v(?=\d)', ''
                $source = "$repo/archive/$ref.tar.gz"
            }
        }
        $name = $name -replace '[^A-Za-z0-9._-]', '-'

        # ------------------------------------------------------------ what will happen
        if (Test-Path "$venv\Scripts\hutch.exe") {
            try { $before = ((& "$venv\Scripts\hutch.exe" --version) -split ' ')[1] } catch { }
        }
        if (-not $updating) {
            $what = if ($version) { "Hutch $version" } elseif ($env:HUTCH_SRC) { "Hutch from $env:HUTCH_SRC" } else { "Hutch from $ref" }
            Write-Host ''
            if ($before) {
                Write-Host "$what will replace Hutch $before in $(Short $root)."
                Write-Host 'Your profiles and sign-ins stay.'
            } else {
                Write-Host "$what goes into $(Short $root), about 700 MB."
                Write-Host "It needs no administrator rights. Setup asks before it changes anything else."
            }
            Write-Host ''
            if ($person -and -not $yes) {
                if ((Read-Host 'Go on? [Y/n]') -match '^\s*[Nn]') { Write-Host 'Nothing changed.'; return }
                Write-Host ''
            }
        }

        New-Item -ItemType Directory -Force (Join-Path $root 'versions'), (Join-Path $root 'logs') | Out-Null
        Set-Content -Encoding UTF8 $log ''
        $claim = Join-Path $root '.installing'
        if (Test-Path $claim) {
            $other = [int](Get-Content $claim)
            if ($other -ne $PID -and (Get-Process -Id $other -ErrorAction SilentlyContinue)) {
                Stop-Install "another installation is running, as process $other" 'Wait for it to finish.'
            }
        }
        Set-Content $claim $PID
        $lock = $claim

        # ------------------------------------------------------------ uv, which installs Python packages
        $env:UV_SYSTEM_CERTS = '1'; $env:UV_NO_PROGRESS = '1'; $env:UV_PYTHON_INSTALL_DIR = Join-Path $root 'python'
        $found = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) {
            $uv = $found.Source
        } else {
            $uv = Join-Path $root 'uv\uv.exe'
            $env:UV_CACHE_DIR = Join-Path $root 'uv\cache'
            if (-not (Test-Path $uv)) {
                $url = 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip'
                try { Fetch $url "$tmp\uv.zip"; Fetch "$url.sha256" "$tmp\uv.sha256" } catch {
                    Stop-Install "uv, which installs Python packages, can't be downloaded: $($_.Exception.Message)" 'Check that this computer reaches github.com, then try again.'
                }
                if ((Sha256 "$tmp\uv.zip") -ne ((Get-Content "$tmp\uv.sha256") -split '\s+')[0]) { Stop-Checksum $url }
                Add-Type -AssemblyName System.IO.Compression.FileSystem
                [IO.Compression.ZipFile]::ExtractToDirectory("$tmp\uv.zip", "$tmp\uv")
                New-Item -ItemType Directory -Force (Join-Path $root 'uv') | Out-Null
                Copy-Item -Force "$tmp\uv\uv.exe" $uv
                Good 'Got uv, which installs Python packages'
            }
        }

        # ------------------------------------------------------------ the new version, beside the current one
        $dir = Join-Path $root "versions\$name"
        for ($n = 2; Test-Path $dir; $n++) { $dir = Join-Path $root "versions\$name-$n" }
        $python = Join-Path $dir 'Scripts\python.exe'
        # Hutch gets a Python of its own, so an update of another one can't break it
        $env:UV_PYTHON_PREFERENCE = 'only-managed'
        $ready = Work 'Preparing Python' $uv @('venv', '--python', '3.13', $dir)
        $env:UV_PYTHON_PREFERENCE = $null
        if (-not $ready -and -not (Work 'Preparing Python' $uv @('venv', '--python', '>=3.10,<3.15', $dir))) {
            Stop-Failed "Python can't be prepared"
        }
        $clock = [Diagnostics.Stopwatch]::StartNew()
        if ($wheel) {
            try { Fetch $source "$tmp\$wheel" } catch {
                Stop-Install "Hutch $version can't be downloaded: $($_.Exception.Message)" 'Check that this computer reaches github.com, then try again.'
            }
            if ((Sha256 "$tmp\$wheel") -ne $expected) { Stop-Checksum $source }
            $source = ([Uri]"$tmp\$wheel").AbsoluteUri
        }
        if (-not (Work "Downloading Hutch $version" $uv @('pip', 'install', '--python', $python, "$package @ $source"))) {
            Stop-Failed "Hutch can't be installed"
        }
        $now = $null
        try { $now = ((& "$dir\Scripts\hutch.exe" --version) -split ' ')[1] } catch { }
        if (-not $now) { Stop-Install "the new version doesn't start" "The whole log is in $(Short $log)." }
        Good "Downloaded Hutch $now" "$([int]$clock.Elapsed.TotalSeconds) s"

        # ------------------------------------------------------------ hand over
        if (Test-Path (Join-Path $dir 'Lib\site-packages\hutch\install.py')) {
            # from here on Hutch does the work: it tries the new version, switches to it, and removes it if it fails
            $env:HUTCH_HOME = $root
            $arguments = @('-I', '-m', 'hutch.install', 'finish', '--extras', $extras, '--source', $source)
            if ($ref) { $arguments += '--ref', $ref }
            & $python @arguments
            $hutch.code = $LASTEXITCODE
            # a version that failed deletes itself, but not the program that was running while it did
            if (Test-Path (Join-Path $dir 'Lib\site-packages\hutch\install.py')) { $dir = $null }
            return
        }

        # a version from before `hutch setup` existed: put it in place and leave the rest to the person
        if (Test-Path $venv) {
            if ((Get-Item -Force $venv).Attributes -band [IO.FileAttributes]::ReparsePoint) { cmd /c rmdir $venv }
            else { Move-Item $venv (Join-Path $root 'versions\before') }
        }
        New-Item -ItemType Directory -Force "$dir\bin" | Out-Null
        foreach ($command in 'hutch', 'hutch-mcp') { Copy-Item "$dir\Scripts\$command.exe" "$dir\bin" }
        New-Item -ItemType Junction -Path $venv -Target $dir | Out-Null
        $dir = $null
        Good "Hutch $now is installed"
        Write-Host "`nThis version has no hutch setup and no hutch update."
        Write-Host 'To connect it to an agent: hutch mcp install --help'
        Write-Host 'To return to the newest version: irm https://hutch.abu.rocks/ps1 | iex'
        if (($env:Path -split ';') -notcontains "$venv\bin") { Write-Host "Add $venv\bin to your PATH to use the hutch command." }
    } catch {
        Write-Host ''
        Write-Host 'hutch:' -ForegroundColor Red -NoNewline
        Write-Host " $($_.Exception.Message)"
        if ($_.Exception.Data['hint']) { Write-Host "       $($_.Exception.Data['hint'])" }
        $hutch.code = 1
    } finally {
        Restore-Settings
        foreach ($path in $dir, $lock, $tmp) {
            # a program that has just ended, or a virus scanner, can hold its files a moment longer
            for ($n = 0; $path -and $n -lt 4 -and (Test-Path $path); $n++) {
                if ($n) { Start-Sleep -Milliseconds 300 }
                Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $path
            }
        }
    }
}
if ($PSCommandPath) { exit $hutch.code }  # as a file, the way `hutch update` runs it, it says how it went
} $args[0]

# Native Windows validation prompt

> Work only in this Hutch checkout in **native Windows PowerShell** as a standard user on a disposable Windows x64 test machine. Do not use WSL, Wine, an elevated shell, a personal browser session or user settings. No registry edits, services, credential access, package downloads, external sites, installs outside the run, live installers, pushes, commits or releases. Use an existing native CPython 3.14 x64 with venv and ensurepip. Use only an existing machine-wide Google Chrome. Require an operator-provided offline input directory `.windows-wheelhouse` at checkout root with the wheel filenames and SHA-256 values in `scripts/windows_wheels.json`. The runner checks the files. Do not fetch or substitute missing artifacts. Run these commands from the checkout. If Python is missing, report NEED_CPYTHON_314_X64 and stop.
>
> ```powershell
> $ErrorActionPreference = 'Stop'
> $runRoot = Join-Path (Get-Location).Path ('.windows-test-' + [guid]::NewGuid().ToString('N'))
> python.exe -I -B scripts/windows_validation.py --root $runRoot --dry-run
> if ($LASTEXITCODE -ne 0) { throw 'Dry run refused the target' }
> python.exe -I -B scripts/windows_validation.py --root $runRoot
> $code = $LASTEXITCODE
> if (Test-Path -LiteralPath "$runRoot/report.json") {
>   Get-Content -Raw -LiteralPath "$runRoot/report.json"
>   Get-Content -Raw -LiteralPath "$runRoot/summary.md"
> }
> ```
>
> Wait for exit, allowing up to 35 minutes. Each packaging command has 180 seconds, the browser worker has 240 seconds and the process drain has 10 seconds. Poll every 30 seconds if the shell yields. Never retry in the same directory. If hung, report HUNG without killing unrelated processes or removing anything. Expect exit 0 for pass, 1 for failure, 2 for refused input/platform, 3 for a missing prerequisite. A block is not a pass. Report a missing report as a failure unless the runner explicitly refused the input. Leave all artifacts and failed cleanup to the owner. No manual deletion.
>
> Report exactly one short summary with these fields in order. Use paths relative to the checkout, never log environment variables or external paths. Use unknown for unavailable measurements.
>
> ```text
> revision =
> native Windows architecture / Python / Hutch / driver / Chrome =
> root / report / summary =
> exit / state / elapsed ms =
> pass / fail / block counts =
> failed or blocked case and code =
> wheel cache bytes / venv bytes =
> descendant processes / residual work files / cleanup =
> evidence limits and next action =
> ```
>
> Count actual case records. Report unexecuted cases separately. The pack tests an offline core Python install from the checkout, including build tools. It does not run install.ps1 or measure a redistributed Python interpreter. The transaction fault cases are local simulations, not evidence of native installer atomicity. The browser case uses a disposable profile, a local HTTP and WebSocket server and forced loss of a second owned browser via its original process handle. No inference of WSL support.

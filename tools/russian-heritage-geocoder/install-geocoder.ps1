# Windows PowerShell 5.1 / Windows 10, 11, Server. Run as the intended Windows user.
[CmdletBinding()]
param(
    [string]$WorkerZip,
    [string]$RgzZip,
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'RSLive\heritage-geocoder'),
    [ValidateRange(1,1440)][int]$IntervalMinutes = 5,
    [ValidateRange(1,1440)][int]$ExecutionLimitMinutes = 10,
    [switch]$RunWhenLoggedOff,
    [switch]$ReplaceRgz,
    [switch]$NoSchedule,
    [switch]$SmokeTest
)
if (-not $WorkerZip) { $WorkerZip = Join-Path $PSScriptRoot 'rslive_heritage_geocoder_v2.zip' }
if (-not $RgzZip) { $RgzZip = Join-Path $PSScriptRoot 'rgz_geocoder.zip' }
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$TaskName = 'RSLive Heritage Geocoder v2'
$Utf8 = New-Object System.Text.UTF8Encoding($false)
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)
$envPath = Join-Path $InstallDir '.env'
$rgzPath = Join-Path $InstallDir 'rgz_geocoder.sqlite'
$runnerPath = Join-Path $InstallDir 'run-geocoder.ps1'
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
function Get-PlainText([Security.SecureString]$Value) {
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Value)
    try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}
function Invoke-Checked([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed (exit $LASTEXITCODE): $Exe" }
}
function Find-Python {
    # Prefer the Python launcher; reject Store aliases or unsupported versions.
    foreach ($candidate in @(@{Name='py.exe';Args=@('-3.12')}, @{Name='py.exe';Args=@('-3')}, @{Name='python.exe';Args=@()})) {
        $cmd = Get-Command $candidate.Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $cmd) { continue }
        $prefix = @($candidate.Args)
        try {
            $out = @(& $cmd.Source @prefix -c 'import sys; assert sys.version_info >= (3, 10); print(sys.executable)' 2>$null)
            if ($LASTEXITCODE -eq 0 -and $out -and (Test-Path -LiteralPath ([string]$out[-1]))) { return [string]$out[-1] }
        } catch { continue }
    }
    throw 'Python 3.10+ not found. Install Python 3.12: winget install --id Python.Python.3.12 --exact --scope user ; reopen PowerShell and rerun.'
}
# Check inputs before changing an existing task. RGZ need not be extracted again.
if (-not (Test-Path -LiteralPath $WorkerZip -PathType Leaf)) { throw "Missing archive: $WorkerZip" }
if (($ReplaceRgz -or -not (Test-Path -LiteralPath $rgzPath -PathType Leaf)) -and -not (Test-Path -LiteralPath $RgzZip -PathType Leaf)) { throw "Missing archive: $RgzZip" }
$basePython = Find-Python
Import-Module ScheduledTasks
$previous = Get-ScheduledTask -TaskName $TaskName -TaskPath '\' -ErrorAction SilentlyContinue
if ($previous -and $previous.State -eq 'Running') { throw 'Existing task is running. Wait for it to finish, or stop it explicitly, then rerun.' }
if ($previous) {
    Disable-ScheduledTask -TaskName $TaskName -TaskPath '\' | Out-Null
    # A task may have begun just before disabling; never replace a running worker.
    if ((Get-ScheduledTask -TaskName $TaskName -TaskPath '\').State -eq 'Running') { throw 'Task is still running. Rerun after it finishes. The schedule is disabled.' }
    Write-Host 'Existing schedule disabled during update. On failure it remains disabled.'
}
New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
# Stage and verify archives; never overwrite existing .env.
$stage = Join-Path ([IO.Path]::GetTempPath()) ('rslive-geocoder-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stage | Out-Null
try {
    $workerStage = Join-Path $stage 'worker'
    Expand-Archive -LiteralPath $WorkerZip -DestinationPath $workerStage -Force
    $required = @('geocode_worker.py','.env.example','requirements.txt','README.md','test_worker.py','status.sql')
    foreach ($name in $required) {
        if (-not (Test-Path -LiteralPath (Join-Path $workerStage $name) -PathType Leaf)) { throw "Invalid worker archive: missing $name" }
    }
    foreach ($name in $required) { Copy-Item -LiteralPath (Join-Path $workerStage $name) -Destination (Join-Path $InstallDir $name) -Force }
    if ($ReplaceRgz -or -not (Test-Path -LiteralPath $rgzPath -PathType Leaf)) {
        $rgzStage = Join-Path $stage 'rgz'
        Expand-Archive -LiteralPath $RgzZip -DestinationPath $rgzStage -Force
        $sourceDb = Join-Path $rgzStage 'rgz_geocoder.sqlite'
        if (-not (Test-Path -LiteralPath $sourceDb -PathType Leaf)) { throw 'RGZ archive has no rgz_geocoder.sqlite at root.' }
        $validateDb = Join-Path $stage 'validate_rgz.py'
        $validateCode = @'
import sqlite3, sys, pathlib
with sqlite3.connect(pathlib.Path(sys.argv[1]).resolve().as_uri() + '?mode=ro', uri=True) as c:
    assert c.execute('SELECT 1 FROM addresses LIMIT 1').fetchone()
'@
        [IO.File]::WriteAllText($validateDb, $validateCode, $Utf8)
        Invoke-Checked $basePython @($validateDb,$sourceDb)
        Copy-Item -LiteralPath $sourceDb -Destination $rgzPath -Force
    }
} finally { Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue }
$python = Join-Path $InstallDir '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { Invoke-Checked $basePython @('-m','venv',(Join-Path $InstallDir '.venv')) }
Invoke-Checked $python @('-m','pip','install','--disable-pip-version-check','-r',(Join-Path $InstallDir 'requirements.txt'))
if (-not (Test-Path -LiteralPath $envPath -PathType Leaf)) {
    $config = [IO.File]::ReadAllText((Join-Path $InstallDir '.env.example'))
    Write-Host 'Paste the PostgreSQL connection URI from Supabase Connect (direct or Session pooler, port 5432). Use the real URL-encoded password. The value will not be echoed.'
    $secret = Read-Host 'DATABASE_URL' -AsSecureString
    $dsn = Get-PlainText $secret
    try {
        if ([string]::IsNullOrWhiteSpace($dsn) -or $dsn -match '[\r\n]' -or $dsn -match '^postgres(?:ql)?://USER:PASSWORD@') { throw 'Invalid or placeholder connection URI.' }
        $lines = @($config -split '\r?\n' | ForEach-Object { if ($_ -match '^DATABASE_URL=') { 'DATABASE_URL=' + $dsn } else { $_ } })
        [IO.File]::WriteAllText($envPath, ($lines -join "`r`n"), $Utf8)
    } finally { $dsn = $null; $lines = $null; $secret.Dispose() }
} else {
    Write-Host 'Existing .env preserved.'
    # Normalize UTF-8 BOM written by some Windows editors; worker expects UTF-8 without BOM.
    $bytes = [IO.File]::ReadAllBytes($envPath)
    if ($bytes.Length -ge 3 -and $bytes[0] -eq 239 -and $bytes[1] -eq 187 -and $bytes[2] -eq 191) {
        [IO.File]::WriteAllText($envPath, [IO.File]::ReadAllText($envPath), $Utf8)
    }
    $bytes = $null
}
# Make working directory explicit for relative RGZ_DB. Environment variables, if set, override .env.
$workerArgs = @('geocode_worker.py','--check')
Push-Location -LiteralPath $InstallDir
try {
    Invoke-Checked $python $workerArgs
    if ($SmokeTest) { Invoke-Checked $python @('geocode_worker.py','--only','rgz') }
} finally { Pop-Location }
$runner = @'
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$logs = Join-Path $root 'logs'
New-Item -ItemType Directory -Path $logs -Force | Out-Null
$stamp = [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss-fff') + '-' + $PID
$outFile = Join-Path $logs ($stamp + '.out.log')
$errFile = Join-Path $logs ($stamp + '.err.log')
$metaFile = Join-Path $logs ($stamp + '.status.log')
try {
    Get-ChildItem -LiteralPath $logs -File -Filter '*.log' | Where-Object { $_.LastWriteTimeUtc -lt [DateTime]::UtcNow.AddDays(-14) } | Remove-Item -Force -ErrorAction SilentlyContinue
    $p = Start-Process -FilePath (Join-Path $root '.venv\Scripts\python.exe') -ArgumentList 'geocode_worker.py' -WorkingDirectory $root -NoNewWindow -Wait -PassThru -RedirectStandardOutput $outFile -RedirectStandardError $errFile
    Set-Content -LiteralPath $metaFile -Value ('exit=' + $p.ExitCode + ' finished_utc=' + [DateTime]::UtcNow.ToString('o')) -Encoding ASCII
    exit $p.ExitCode
} catch {
    Set-Content -LiteralPath $metaFile -Value ('launcher failed: ' + $_.Exception.GetType().Name) -Encoding ASCII
    exit 1
}
'@
[IO.File]::WriteAllText($runnerPath, $runner, $Utf8)
if ($NoSchedule) { Write-Host "Installed and checked: $InstallDir (schedule not registered; any previous schedule remains disabled)."; return }
# TimeTrigger with an omitted Duration repeats indefinitely (Task Scheduler XML schema).
# XML avoids the TimeSpan.MaxValue overflow of some ScheduledTasks versions.
function XmlEscape([string]$v) { [Security.SecurityElement]::Escape($v) }
$start = (Get-Date).AddMinutes(1).ToString('yyyy-MM-ddTHH:mm:ss')
$interval = [System.Xml.XmlConvert]::ToString([TimeSpan]::FromMinutes($IntervalMinutes))
$limit = [System.Xml.XmlConvert]::ToString([TimeSpan]::FromMinutes($ExecutionLimitMinutes))
$psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$actionArgs = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $runnerPath + '"'
$logonType = if ($RunWhenLoggedOff) { 'Password' } else { 'InteractiveToken' }
$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>RSLive geocoder v2; queues only; logs in installation directory.</Description></RegistrationInfo>
  <Triggers><TimeTrigger><Repetition><Interval>$interval</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><StartBoundary>$start</StartBoundary><Enabled>true</Enabled></TimeTrigger></Triggers>
  <Principals><Principal id="Worker"><UserId>$(XmlEscape $account)</UserId><LogonType>$logonType</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><StartWhenAvailable>true</StartWhenAvailable><Enabled>true</Enabled><WakeToRun>false</WakeToRun><ExecutionTimeLimit>$limit</ExecutionTimeLimit></Settings>
  <Actions Context="Worker"><Exec><Command>$(XmlEscape $psExe)</Command><Arguments>$(XmlEscape $actionArgs)</Arguments><WorkingDirectory>$(XmlEscape $InstallDir)</WorkingDirectory></Exec></Actions>
</Task>
"@
if ($RunWhenLoggedOff) {
    Write-Host "Enter the Windows account password for $account (not PIN, not Supabase password). It is passed to Task Scheduler only."
    $pw = Read-Host 'Windows password' -AsSecureString
    $plain = Get-PlainText $pw
    try { Register-ScheduledTask -TaskName $TaskName -TaskPath '\' -Xml $xml -User $account -Password $plain -Force | Out-Null }
    finally { $plain = $null; $pw.Dispose() }
} else { Register-ScheduledTask -TaskName $TaskName -TaskPath '\' -Xml $xml -Force | Out-Null }
$registered = Get-ScheduledTask -TaskName $TaskName -TaskPath '\'
if (-not $registered -or $registered.State -eq 'Disabled') { throw 'Task did not register as enabled.' }
Write-Host "Installed: $InstallDir"
Write-Host "Task: $TaskName, every $IntervalMinutes minute(s), logon type: $logonType. First run starts in about one minute."
Write-Host "Logs: $(Join-Path $InstallDir 'logs')"
Write-Host "Config: $envPath"
Get-ScheduledTaskInfo -TaskName $TaskName -TaskPath '\' | Format-List NextRunTime, LastRunTime, LastTaskResult

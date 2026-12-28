# RMM Backup runner (winimg). Engine 'winimg': the host's own image tool does the work; this script only launches it and
# reports through the normal backup runner protocol (start report, ##PROGRESS lines + live log, cancel poll, done report).
# It never asks the server for a job document: there is no repository and no secret here.
#
# Input (env, set by the dispatcher): RMM_BACKUP_API, RMM_BACKUP_TOKEN (one run, expires).
# Optional (env, or the same names as arguments): RMM_WINIMG_MAX_UPLOAD_MBPS, RMM_WINIMG_MAX_READ_MBPS (default 0 = unlimited).
# The tool: C:\ProgramData\winimg\run.ps1 ; status file state\status-srg-files-vm-c.json ; result logs\last-run.json.
# Takes no input from the server other than the run's own token. Windows PowerShell 5.1 compatible.
param([string]$MaxUploadMbps = '', [string]$MaxReadMbps = '')

$ErrorActionPreference = 'Continue'
$Api = $env:RMM_BACKUP_API
$Token = $env:RMM_BACKUP_TOKEN
if (-not $Api -or -not $Token) { Write-Output 'RMM_BACKUP_API / RMM_BACKUP_TOKEN not set'; exit 2 }
if (-not $MaxUploadMbps) { $MaxUploadMbps = [string]$env:RMM_WINIMG_MAX_UPLOAD_MBPS }
if (-not $MaxReadMbps) { $MaxReadMbps = [string]$env:RMM_WINIMG_MAX_READ_MBPS }
if ($MaxUploadMbps -notmatch '^\d+(\.\d+)?$') { $MaxUploadMbps = '0' }
if ($MaxReadMbps -notmatch '^\d+(\.\d+)?$') { $MaxReadMbps = '0' }

$Tool = 'C:\ProgramData\winimg'
$RunPs1 = Join-Path $Tool 'run.ps1'
$StatusFile = Join-Path $Tool 'state\status-srg-files-vm-c.json'
$ResultFile = Join-Path $Tool 'logs\last-run.json'
$Target = 'C:'
$Headers = @{ 'X-Backup-Token' = $Token }
$T0 = Get-Date
$Work = Join-Path $env:ProgramData 'RMMBackup\work'
if (-not (Test-Path $Work)) { New-Item -ItemType Directory -Path $Work -Force | Out-Null }
$LogFile = Join-Path $Work "winimg-$PID.log"
$OutFile = Join-Path $Work "winimg-$PID.out"
$ErrFile = Join-Path $Work "winimg-$PID.err"
Set-Content -Path $LogFile -Value '' -Encoding UTF8
foreach ($f in @($OutFile, $ErrFile)) { Set-Content -Path $f -Value '' -Encoding UTF8 }
$script:SentOff = [int64]0
$script:PumpOff = @{ $OutFile = [int64]0; $ErrFile = [int64]0 }
$script:Proc = $null

function Log([string]$msg) {
    $line = '{0} {1}' -f (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'), $msg
    Write-Output $line
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}
function Json-Str([string]$v) { return (ConvertTo-Json -InputObject ([string]$v) -Compress) }

function Post-Report([string]$body) {
    try {
        Invoke-RestMethod -Method Post -Uri "$Api/backup/agent/report/" -Headers $Headers -TimeoutSec 30 `
            -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body)) | Out-Null
    } catch { Write-Host "could not post the report to ${Api}: $($_.Exception.Message)" }
}

# ##PROGRESS {json}: same keys as the restic runner (action, pct, done, total, eta, speed, avg, target), bytes and bytes/s
function Send-Progress([string]$action, $st) {
    try {
        $o = [ordered]@{ action = ($action -replace '[^A-Za-z0-9 ,.()/+:_-]', '') }
        if ($st) {
            if ($null -ne $st.pct) { $o.pct = [double]$st.pct }
            if ($null -ne $st.bytes_read) { $o.done = [int64]$st.bytes_read }
            if ($null -ne $st.source_size) { $o.total = [int64]$st.source_size }
            if ($null -ne $st.eta_seconds) { $o.eta = $st.eta_seconds }
            if ($null -ne $st.read_mbps -and $null -ne $st.avg_upload_mbps) {
                $o.action = $o.action + (' - read {0:N1} MB/s, upload {1:N2} MB/s' -f [double]$st.read_mbps, [double]$st.avg_upload_mbps) -replace ',', '.'
            }
            if ($null -ne $st.read_mbps) { $o.speed = [int64]([double]$st.read_mbps * 1e6) }
            if ($null -ne $st.avg_upload_mbps) { $o.avg = [int64]([double]$st.avg_upload_mbps * 1e6) }
        }
        $o.target = $Target
        Add-Content -Path $LogFile -Value ('##PROGRESS ' + ($o | ConvertTo-Json -Compress)) -Encoding UTF8
    } catch { }
}

# the tool's own run log (logs\backup-<ts>.log: progress every 15 s, errors) -> our log, without the ##PROGRESS lines
$script:SrvOff = [int64]0
$script:SrvPath = $null
function Pump-SrvLog {
    try {
        if (-not $script:SrvPath) {
            $c = Get-ChildItem (Join-Path $Tool 'logs') -Filter 'backup-*.log' -ErrorAction SilentlyContinue |
                Where-Object { $_.LastWriteTime -ge $T0.AddSeconds(-5) } | Sort-Object LastWriteTime | Select-Object -Last 1
            if ($c) { $script:SrvPath = $c.FullName }
        }
        if (-not $script:SrvPath) { return }
        $fs = [IO.File]::Open($script:SrvPath, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
        try {
            if ($script:SrvOff -ge $fs.Length) { return }
            $n = [int][Math]::Min(262144, $fs.Length - $script:SrvOff)
            $buf = New-Object byte[] $n
            $fs.Position = $script:SrvOff
            $got = $fs.Read($buf, 0, $n)
            $nl = [Array]::LastIndexOf($buf, [byte]10, $got - 1)
            if ($nl -lt 0) { return }
            $text = [Text.Encoding]::UTF8.GetString($buf, 0, $nl + 1)
            $script:SrvOff += ($nl + 1)
            foreach ($l in ($text -split "`n")) {
                $l = $l.TrimEnd("`r")
                if ($l.Trim() -and $l -notmatch '##PROGRESS') { Add-Content -Path $LogFile -Value $l -Encoding UTF8 }
            }
        } finally { $fs.Dispose() }
    } catch { }
}

# new complete lines of the tool's stdout / stderr files -> our log
function Pump-Tool {
    foreach ($f in @($OutFile, $ErrFile)) {
        try {
            $fs = [IO.File]::Open($f, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
            try {
                $off = $script:PumpOff[$f]
                if ($off -ge $fs.Length) { continue }
                $buf = New-Object byte[] ([int][Math]::Min(65536, $fs.Length - $off))
                $fs.Position = $off
                $got = $fs.Read($buf, 0, $buf.Length)
                if ($got -le 0) { continue }
                $nl = [Array]::LastIndexOf($buf, [byte]10, $got - 1)
                $cut = $got
                if ($script:Proc -and -not $script:Proc.HasExited) { if ($nl -ge 0) { $cut = $nl + 1 } else { continue } }
                $text = [Text.Encoding]::UTF8.GetString($buf, 0, $cut)
                $script:PumpOff[$f] = $off + $cut
                $text = ($text -replace '(?m)^##PROGRESS', '#PROGRESS').TrimEnd("`r", "`n")
                if ($text) { Add-Content -Path $LogFile -Value $text -Encoding UTF8 }
            } finally { $fs.Dispose() }
        } catch { }
    }
}

# live log: {token, offset, chunk}, offset = BYTES already sent; on a rejection resume at the offset the server names
function Send-Log {
    try {
        $fs = [IO.File]::Open($LogFile, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
        try {
            $loops = 0
            while ($loops -lt 64) {
                $loops++
                $len = $fs.Length
                if ($script:SentOff -gt $len) { $script:SentOff = $len }
                if ($script:SentOff -ge $len) { break }
                $want = [int][Math]::Min(65536, $len - $script:SentOff)
                $buf = New-Object byte[] $want
                $fs.Position = $script:SentOff
                $got = $fs.Read($buf, 0, $want)
                if ($got -le 0) { break }
                $cut = $got
                $nl = [Array]::LastIndexOf($buf, [byte]10, $got - 1)
                if ($nl -ge 0) { $cut = $nl + 1 } elseif ($got -lt 65536 -and $script:Proc -and -not $script:Proc.HasExited) { break }
                $body = @{ token = $Token; offset = $script:SentOff; chunk = [Text.Encoding]::UTF8.GetString($buf, 0, $cut) } | ConvertTo-Json -Compress
                try {
                    Invoke-RestMethod -Method Post -Uri "$Api/backup/agent/log/" -Headers $Headers -TimeoutSec 20 `
                        -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body)) | Out-Null
                } catch {
                    try {
                        $b = $null
                        if ($_.ErrorDetails -and $_.ErrorDetails.Message) { $b = [string]$_.ErrorDetails.Message }
                        if ($b) { $o = $b | ConvertFrom-Json -ErrorAction Stop; if ($null -ne $o.offset -and [int64]$o.offset -ge 0) { $script:SentOff = [Math]::Min([int64]$o.offset, $len) } }
                    } catch { }
                    break   # nothing is dropped: the next tick resends from SentOff
                }
                $script:SentOff += $cut
            }
        } finally { $fs.Dispose() }
    } catch { }
}

function Read-Json([string]$path) {
    try { if (Test-Path $path) { return (Get-Content -Path $path -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop) } } catch { }
    return $null
}

function Stop-Tree {
    if ($script:Proc -and -not $script:Proc.HasExited) {
        try { & taskkill.exe /PID $script:Proc.Id /T /F 2>&1 | Out-Null } catch { }
        try { $script:Proc.WaitForExit(20000) | Out-Null } catch { }
    }
}

function Test-CancelRequested {
    try {
        $r = Invoke-RestMethod -Uri "$Api/backup/agent/cancel/" -Headers $Headers -UseBasicParsing -TimeoutSec 20   # also the heartbeat
        if ($r.cancel -eq $true) { return $true }
    } catch { }
    return $false
}

function Report-Done([string]$status, [string]$message, $result) {
    $act = 'finished'
    if ($status -eq 'error') { $act = 'failed' } elseif ($status -eq 'cancelled') { $act = 'cancelled' }
    Log "result: $status - $message"
    Send-Progress $act $null
    Pump-Tool
    Pump-SrvLog
    Send-Log
    $tail = (Get-Content -Path $LogFile -Tail 300 -ErrorAction SilentlyContinue) -join "`n"
    $added = [int64]0; $total = [int64]0
    if ($result -and $status -ne 'cancelled') {
        $inner = $result.result
        if ($inner -is [string]) { try { $inner = $inner | ConvertFrom-Json -ErrorAction Stop } catch { $inner = $null } }
        if ($inner -and $null -ne $inner.bytes_uploaded) { $added = [int64]$inner.bytes_uploaded }
        if ($inner -and $null -ne $inner.bytes_read) { $total = [int64]$inner.bytes_read }
    }
    $body = @{
        phase = 'done'; status = $status; message = $message; bytes_added = $added; total_bytes = $total
        duration_seconds = [int]((Get-Date) - $T0).TotalSeconds; log = $tail
    } | ConvertTo-Json -Compress
    [void](Post-Report $body)
}

# ---- run
[void](Post-Report ('{"phase":"start","message":' + (Json-Str ('winimg started on ' + $env:COMPUTERNAME)) + '}'))
Log "winimg run starting (max upload $MaxUploadMbps Mbit/s, max read $MaxReadMbps Mbit/s)"
if (-not (Test-Path $RunPs1)) { Report-Done 'error' "$RunPs1 not found on this host" $null; exit 1 }
Remove-Item $ResultFile -Force -ErrorAction SilentlyContinue   # a leftover from an earlier run must never be mistaken for this one's

$psExe = (Get-Command powershell.exe -ErrorAction SilentlyContinue).Source
if (-not $psExe) { $psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe' }
$argList = '-NoProfile -ExecutionPolicy Bypass -File "' + $RunPs1 + '" -MaxUploadMbps ' + $MaxUploadMbps + ' -MaxReadMbps ' + $MaxReadMbps
$cancelled = $false
try {
    $script:Proc = Start-Process -FilePath $psExe -ArgumentList $argList -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $OutFile -RedirectStandardError $ErrFile
} catch { Report-Done 'error' "could not start run.ps1: $($_.Exception.Message)" $null; exit 1 }

$last = Get-Date '2000-01-01'
while ($true) {
    $exited = $script:Proc.HasExited
    if (((Get-Date) - $last).TotalSeconds -ge 15 -or $exited) {
        $last = Get-Date
        Send-Progress 'imaging C:' (Read-Json $StatusFile)
        Pump-Tool
        Pump-SrvLog
        Send-Log
        if (-not $exited -and (Test-CancelRequested)) {
            $cancelled = $true
            Log 'stop requested by an operator: stopping run.ps1 and its child processes'
            Stop-Tree
            break
        }
    }
    if ($exited) { break }
    Start-Sleep -Seconds 1
}
try { $script:Proc.WaitForExit() } catch { }
$exitCode = $null
try { $exitCode = $script:Proc.ExitCode } catch { }

$result = Read-Json $ResultFile
$trusted = $false
if ($result -and $result.finished) {
    try { $trusted = ([datetimeoffset]::Parse([string]$result.finished) -gt [datetimeoffset]$T0) } catch { $trusted = $false }
}
if ($cancelled) {
    Report-Done 'cancelled' 'cancelled by an operator (winimg stopped)' $null
} elseif ($trusted) {
    $ok = $true
    if ($null -ne $result.status) { $ok = (([string]$result.status).ToLower() -in @('ok', 'success', 'succeeded', 'completed', 'done')) }
    elseif ($null -ne $result.success) { $ok = [bool]$result.success }
    elseif ($null -ne $result.ok) { $ok = [bool]$result.ok }
    if ($ok -and $exitCode -ne 0 -and $null -ne $exitCode) { $ok = $false }
    $msg = [string]$result.message
    if (-not $msg) { $msg = if ($ok) { 'winimg finished' } else { "winimg failed (exit $exitCode)" } }
    Report-Done $(if ($ok) { 'ok' } else { 'error' }) $msg $result
} else {
    Report-Done 'error' "winimg ended (exit $exitCode) without a fresh result in $ResultFile" $null
}
Remove-Item $OutFile, $ErrFile -Force -ErrorAction SilentlyContinue

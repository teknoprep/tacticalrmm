# RMM backup runner - Windows (PowerShell 5.1+, runs as SYSTEM). Dispatched by the RMM backup
# module; edit it in the source tree (backup/runners/windows.ps1), not in the Script Manager.
#
# Input (env, set by the dispatcher): RMM_BACKUP_API, RMM_BACKUP_TOKEN (one run, expires).
# Paths, destination and the repository password are fetched with that token, so nothing secret
# is in the script body, its arguments, or the TRMM audit log.
# Destinations: S3 (native), SMB / FTP / SFTP (through rclone, no drive mapping), local path.
# NFS is Linux-only. Open files are read from a VSS shadow copy (restic --use-fs-snapshot).
#
# Settings come from the job document the server sends (keys rmm_backup_consistency, rmm_backup_backuptype,
# rmm_backup_include_systemstate, rmm_backup_all_drives, rmm_backup_db_hooks, rmm_backup_include_docker; paths and
# excludes). The same names as RMM_BACKUP_* in the agent's own environment override the document
# (break-glass, the same contract as the Linux runner):
#   RMM_BACKUP_CONSISTENCY  none | crash | app   (default none = plain VSS file backup)
#   RMM_BACKUP_BACKUPTYPE   files | image | both   (default files; the legacy value systemstate = files + INCLUDE_SYSTEMSTATE)
#                           files        the VSS file pass (the job's paths, or every drive with ALL_DRIVES)
#                           image, both  the file pass + file-based system state + bare-metal image (wbadmin, image only)
#   RMM_BACKUP_INCLUDE_SYSTEMSTATE  1 = also take the FILE-BASED system state (registry hives from a shadow copy, AD DS on a DC,
#                           SYSVOL, boot/BCD, COM+, WMI, ... + manifest.json; no wbadmin, nothing installed) as its OWN snapshot (additive: files, image
#                           or both keep running; a job with no paths and this on is a system-state-only job). The system
#                           state snapshot shares the run id and carries the tags rmm-backup, run-<id>, job-<id>, systemstate.
#                           A system-state failure ends the run `warn` ("system state failed: ...") - the file snapshot stays.
#   RMM_BACKUP_ALL_DRIVES   1 = back up every local fixed volume with a drive letter (DriveType 3), not the paths
#   RMM_BACKUP_IMAGE_MODE   off | image | both   legacy local override of BACKUPTYPE (no longer sent by the server)
# HARD RULE: raw device or pseudo content is never backed up. Only DriveType=3 volumes with a drive letter;
# the staging and repository volumes are left out; C:\Windows\Temp, pagefile.sys, hiberfil.sys and swapfile.sys
# are always excluded, and so are this runner's own folders.
#   RMM_BACKUP_DB_HOOKS     JSON list; type sqlserver entries: {type, database, optional instance}
#   RMM_BACKUP_FREEZE_MAX, RMM_BACKUP_COW_PERCENT  Linux only, read and ignored here
# The report adds consistency_achieved, snapshot_backend, freeze_ms and hook_results.
#
#   RMM_BACKUP_INCLUDE_MEDIA  none (default) | all | selected. Removable (DriveType 2) and network (DriveType 4 / SMB mapping)
#                           volumes are EXCLUDED unless this is on. all = every one connected at run time, re-detected on
#                           every run; selected = the entries of RMM_BACKUP_MEDIA_PATHS that are connected now (the rest are
#                           skipped with one log line, never an error). They cannot be VSS-snapshotted (FAT/exFAT sticks,
#                           shares), so they are NOT in the --use-fs-snapshot pass: a SECOND restic run without it backs them
#                           up (tags rmm-backup, run-<id>, job-<id>, media). If that run fails the result is warn, never ok.
#   RMM_BACKUP_MEDIA_PATHS  JSON [{"kind":"removable|network|fixed","path":"E:\\" or "\\\\srv\\share","label":"..."}]
#                           (fixed volumes that are listed stay in the ordinary VSS pass)
#   RMM_BACKUP_MODE=media   no repository: lists the connected volumes and posts them (the web form's "Scan now")
# Browse + restore (env RMM_BACKUP_MODE, default backup):
#   list     read-only `restic snapshots --json` (+ up to 20 `restic stats` when there is no summary) / `restic ls --json <snap> <dir>` (one level). No init, no
#            host mutex, no restic lock; fails when the repository is missing. At most 5000 entries.
#   restore  files: `restic restore <snap> --include <path>... --target <dir> --verify`, never --delete. Restic
#            names snapshot paths /C/Users/x, so a new target holds <target>\C\Users\x. Restoring over the
#            originals (overwrite, confirmed by the operator) restores into a staging folder first and copies
#            each path from there to C:\Users\x.
#            image: the image is restored as a FILE to a new path (restic dump). No wbadmin restore.

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Api = $env:RMM_BACKUP_API
$Token = $env:RMM_BACKUP_TOKEN
if (-not $Api -or -not $Token) { Write-Output 'RMM_BACKUP_API / RMM_BACKUP_TOKEN not set'; exit 2 }

$Mode = ([string]$env:RMM_BACKUP_MODE).Trim().ToLower()
if (-not $Mode) { $Mode = 'backup' }
if ($Mode -cnotmatch '^(backup|list|restore|media)$') { Write-Output 'RMM_BACKUP_MODE must be backup, list, restore or media'; exit 2 }
$script:MediaVolumes = @()
$ListMax = 5000
$script:ListNodes = @(); $script:ListSnaps = ''; $script:ListTrunc = $false
$script:ListSizes = ''
$script:ResFiles = 0; $script:ResBytes = 0; $script:ListOp = ''

$Base = Join-Path $env:ProgramData 'RMMBackup'
$Bin = Join-Path $Base 'bin'
$Work = Join-Path $Base 'work'
foreach ($d in @($Base, $Bin, $Work, (Join-Path $Base 'cache'))) {
    if (-not (Test-Path $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
}
# SYSTEM and Administrators only: the cache and work files describe the backup
& icacls $Base /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' 2>&1 | Out-Null

# one log per runner process: a job queued behind the host mutex must not write into the log of
# the run that holds it (old logs of killed runners are swept)
Get-ChildItem $Work -Filter 'run-*.log' -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-1) } | Remove-Item -Force -ErrorAction SilentlyContinue
$LogFile = Join-Path $Work "run-$PID.log"
Set-Content -Path $LogFile -Value '' -Encoding UTF8
$T0 = Get-Date
$Headers = @{ 'X-Backup-Token' = $Token }
$script:Reported = $false
$CancelFlag = Join-Path $Work "cancel-$PID.flag"
Remove-Item $CancelFlag -Force -ErrorAction SilentlyContinue
$script:PollJob = $null
$script:Stats = @{ bytes_added = 0; total_bytes = 0; files_new = 0; snapshots = 0; snapshot_id = ''; systemstate_snapshot_id = ''; systemstate_bytes = $null; systemstate_added = $null }
$script:StateFailed = $false
$script:FilesSnap = 
# run summary: $null = unknown (sent as null)
$script:Sum = @{ files_changed = $null; files_unmodified = $null; files_deleted = $null; bytes_new_files = $null; bytes_removed = $null; total_files = $null; diff_parent = '' }
$script:Warns = @()
$script:Skipped = @()
function Add-Warn([string]$m) { if ($script:Warns.Count -lt 50) { $script:Warns += ([string]$m).Substring(0, [Math]::Min(500, ([string]$m).Length)) } }
function Add-Skip([string]$path, [string]$reason) {
    if ($script:Skipped.Count -lt 200) {
        $script:Skipped += @{ path = ([string]$path).Substring(0, [Math]::Min(500, ([string]$path).Length)); reason = ([string]$reason).Substring(0, [Math]::Min(200, ([string]$reason).Length)) }
    }
}
$script:Consistency = 'none'
$script:SnapBackend = 'vss'
$script:FreezeMs = 0
$script:HookResults = @{}
$script:StepErrors = @()
$script:SqlStageDir = ''
$script:WsbDir = ''
$script:DockerDetected = $false
$script:DockerContainers = 0
$script:DockerProjects = @()
$script:DockerFiles = @()
$script:DockerExport = Join-Path $Base 'export'   # not under work: work is excluded from every backup
$script:VolumesSeen = @()
$script:NeverDirs = @()
# Go-template format strings, built so the script text holds no double braces (the RMM script engine reads those)
$script:FmtNames = '{' + '.Names}'
$script:FmtImages = '{' + '.Repository}:' + '{' + '.Tag}'

function Log([string]$msg) {
    $line = '{0} {1}' -f (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'), $msg
    Write-Output $line
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}
# Side-effect-only log line for use INSIDE any function whose return value is consumed: Log writes to the output
# stream, so a bare Log in such a function pollutes its result (an array of log strings is always truthy).
# Note writes the same line to the log file and to the host (Write-Host, still in the script's console output / live log)
# but never to the output stream, so the function's return value stays exactly what it returns.
function Note([string]$msg) {
    $line = '{0} {1}' -f (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'), $msg
    Write-Host $line
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

# ---- progress telemetry: `##PROGRESS {json}` lines in the log (the server parses them out of the live log and does not
# store them). Keys: action, pct (0-100), done / total (bytes), eta (s), files, and the throughput keys: speed (bytes/s over the
# last sample window), avg (bytes/s since the current target started), run_avg (bytes/s over the whole run so far), target (the
# volume / path being backed up). Unknown ones are left out.
$script:Phase = ''
$script:LastProgAt = $null
$script:Target = ''          # what is being backed up right now
$script:TgtFixed = $false    # true: the target is set by the step (image / system state), not guessed from restic's current files
$script:TgtT0 = $null        # when the current target started
$script:TgtD0 = [int64]0     # restic bytes_done when it started
$script:PrevT = $null        # previous sample (time, bytes_done)
$script:PrevD = [int64]0
$script:RunT0 = $null        # first target of the run
$script:Carry = [int64]0     # bytes of earlier restic runs of this job (bytes_done restarts at 0 with each one)
$script:Cand = ''
function Send-Progress([string]$action, $pct, $done, $total, $eta, $files, $speed = $null, $avg = $null, $target = $null, $runAvg = $null) {
    try {
        $o = [ordered]@{ action = ($action -replace '[^A-Za-z0-9 ,.()/+:_-]', '') }
        if ($null -ne $pct) { $o.pct = $pct }
        if ($null -ne $done) { $o.done = $done }
        if ($null -ne $total) { $o.total = $total }
        if ($null -ne $eta) { $o.eta = $eta }
        if ($null -ne $files) { $o.files = $files }
        if ($null -ne $speed) { $o.speed = [int64]$speed }
        if ($null -ne $avg) { $o.avg = [int64]$avg }
        if ($null -ne $runAvg) { $o.run_avg = [int64]$runAvg }
        if ($target) { $o.target = (([string]$target) -replace '[\x00-\x1f"]', '').Trim() }
        Add-Content -Path $LogFile -Value ('##PROGRESS ' + ($o | ConvertTo-Json -Compress)) -Encoding UTF8
    } catch { }
}
function Set-Phase([string]$name) { $script:Phase = $name; Send-Progress $name $null $null $null $null $null $null $null $script:Target }
# A new target (the next volume of an image, the folder being uploaded, a drive the file pass moved to): resets the per-target
# average and says so with a ##PROGRESS line of its own.
function Set-Target([string]$t, [bool]$fixed = $false, [int64]$baseDone = 0) {
    $now = Get-Date
    $script:Target = $t; $script:TgtFixed = $fixed; $script:TgtT0 = $now; $script:TgtD0 = $baseDone
    $script:PrevT = $null; $script:PrevD = $baseDone; $script:Cand = ''
    if (-not $script:RunT0) { $script:RunT0 = $now }
    $act = $script:Phase; if (-not $act) { $act = 'backing up files' }
    Send-Progress $act $null $null $null $null $null $null $null $t $null
}
# The drive restic is reading, when its status line names a file with a drive letter (C:\x or /C/x); '' when it cannot be told.
function Get-StatusTarget($st) {
    try {
        $cf = @($st.current_files)
        if ($cf.Count -gt 0) {
            $f = [string]$cf[0]
            if ($f -cmatch '^([A-Za-z]):[\\/]') { return ($Matches[1].ToUpper() + ':\') }
            if ($f -cmatch '^[\\/]([A-Za-z])[\\/]') { return ($Matches[1].ToUpper() + ':\') }
        }
    } catch { }
    return ''
}
# The job's common root: the single drive all paths are on, otherwise the drives listed. Never a guess about one file.
function Get-JobRoot($paths) {
    $d = @(@($paths) | ForEach-Object { if ([string]$_ -match '^([A-Za-z]):') { $Matches[1].ToUpper() + ':\' } } | Select-Object -Unique)
    if ($d.Count -eq 0) { return 'all paths' }
    return ($d -join ', ')
}
function Format-Size([double]$b) {
    $u = @('B', 'KiB', 'MiB', 'GiB', 'TiB'); $i = 0
    while ($b -ge 1024 -and $i -lt 4) { $b = $b / 1024; $i++ }
    if ($i -eq 0) { return ('{0:N0} {1}' -f $b, $u[$i]) }
    return ('{0:N1} {1}' -f $b, $u[$i])
}
# One restic --json status line -> one compact human line + one ##PROGRESS line, at most once every 2 s.
function Write-ResticStatus([string]$ln) {
    $now = Get-Date
    if ($script:LastProgAt -and (($now - $script:LastProgAt).TotalSeconds -lt 2)) { return }
    $script:LastProgAt = $now
    try {
        $st = $ln | ConvertFrom-Json
        $act = $script:Phase; if (-not $act) { $act = 'backing up files' }
        $pct = $null; if ($null -ne $st.percent_done) { $pct = [Math]::Round([double]$st.percent_done * 100, 1) }
        $done = $null; if ($null -ne $st.bytes_done) { $done = [int64]$st.bytes_done }
        $total = $null; if ($null -ne $st.total_bytes -and [int64]$st.total_bytes -gt 0) { $total = [int64]$st.total_bytes }
        $eta = $null; if ($null -ne $st.seconds_remaining) { $eta = [int]$st.seconds_remaining }
        $files = $null; if ($null -ne $st.files_done) { $files = [int64]$st.files_done }
        # throughput, computed here from (done, now): speed over the last sample window, avg since the target started
        $speed = $null; $avg = $null; $runAvg = $null
        if ($null -ne $done) {
            if ($done -lt $script:PrevD) { $script:Carry += $script:PrevD; $script:TgtD0 = 0; $script:PrevT = $null }   # a new restic run
            if (-not $script:TgtT0) { $script:TgtT0 = $now; $script:TgtD0 = 0 }
            if (-not $script:RunT0) { $script:RunT0 = $now }
            if ($script:PrevT) {
                $dt = ($now - $script:PrevT).TotalSeconds
                if ($dt -gt 0.2) { $speed = [int64][Math]::Max(0, ($done - $script:PrevD) / $dt) }
            }
            $ta = ($now - $script:TgtT0).TotalSeconds
            if ($ta -gt 0.5) { $avg = [int64][Math]::Max(0, ($done - $script:TgtD0) / $ta) }
            $ra = ($now - $script:RunT0).TotalSeconds
            if ($ra -gt 0.5) { $runAvg = [int64][Math]::Max(0, ($script:Carry + $done) / $ra) }
            $script:PrevT = $now; $script:PrevD = [int64]$done
        }
        # files mode: the drive of the file restic is on now (only when it names one, and it must hold for two samples)
        if (-not $script:TgtFixed -and $null -ne $done) {
            $c = Get-StatusTarget $st
            if ($c -and $c -cne $script:Target) {
                if ($c -ceq $script:Cand) { Set-Target $c $false ([int64]$done); $script:PrevT = $now; $avg = $null } else { $script:Cand = $c }
            } elseif ($c) { $script:Cand = '' }
        }
        $h = 'progress: ' + $act
        if ($script:Target) { $h += ' [' + $script:Target + ']' }
        if ($null -ne $pct) { $h += " $pct%" }
        if ($null -ne $done) { $h += ' ' + (Format-Size $done) }
        if ($null -ne $total) { $h += ' of ' + (Format-Size $total) }
        if ($null -ne $files) { $h += ", $files files" }
        if ($null -ne $speed) { $h += ', ' + (Format-Size $speed) + '/s' }
        if ($null -ne $avg) { $h += ', avg ' + (Format-Size $avg) + '/s' }
        if ($null -ne $eta) { $h += ', ETA ' + [TimeSpan]::FromSeconds($eta).ToString('hh\:mm\:ss') }
        Add-Content -Path $LogFile -Value ('{0} {1}' -f (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'), $h) -Encoding UTF8
        Send-Progress $act $pct $done $total $eta $files $speed $avg $script:Target $runAvg
    } catch { }
}

# JSON for one string value (PS 5.1 ConvertTo-Json on a bare string gives a quoted JSON string)
function Json-Str([string]$v) { return (ConvertTo-Json -InputObject ([string]$v) -Compress) }

function Report-Read([string]$status, [string]$message) {
    $tail = (Get-Content -Path $LogFile -Tail 300 -ErrorAction SilentlyContinue) -join "`n"
    $b = New-Object Text.StringBuilder
    [void]$b.Append('{"phase":"done","status":' + (Json-Str $status) + ',"message":' + (Json-Str $message) + ',')
    if ($Mode -ceq 'media') {
        if ($status -ceq 'ok') { [void]$b.Append('"media":' + (ConvertTo-MediaJson @($script:MediaVolumes)) + ',') }
    } elseif ($Mode -ceq 'list') {
        [void]$b.Append('"op":' + (Json-Str $script:ListOp) + ',"truncated":' + $(if ($script:ListTrunc) { 'true' } else { 'false' }) + ',')
        if ($status -ceq 'ok' -and $script:ListOp -ceq 'ls') {
            [void]$b.Append('"entries":[' + (@($script:ListNodes) -join ',') + '],')
        } elseif ($status -ceq 'ok') {
            $sn = $script:ListSnaps; if (-not $sn) { $sn = '[]' }
            [void]$b.Append('"snapshots":' + $sn + ',"sizes":{' + [string]$script:ListSizes + '},')
        }
    } else {
        [void]$b.Append('"files_restored":' + [int64]$script:ResFiles + ',"bytes_restored":' + [int64]$script:ResBytes + ',')
    }
    [void]$b.Append('"log":' + (Json-Str $tail) + '}')
    try {
        Invoke-RestMethod -Method Post -Uri "$Api/backup/agent/report/" -Headers $Headers `
            -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($b.ToString())) | Out-Null
    } catch { Write-Output "could not post the result to ${Api}: $($_.Exception.Message)" }
}

# ---------------------------------------------------------------- live log
# Every 10 s (and once more before the final report) the new bytes of the log go to
# /backup/agent/log/ as {token, offset, chunk}: offset = BYTES already sent (the log file is read as bytes, so
# non-ASCII text counts right), chunk <= 64 KB cut at a line end. The same scriptblock runs in a background job
# (loop) and inline (final flush). The whole log stays in the local file until the run ends, so on any rejection
# (409 = the server tells us in `offset` where it wants to resume) the sent-offset is RESET to the server's value
# and the rest is resent from there. After 3 consecutive rejections the runner stops posting, copies the
# undelivered rest to run-<pid>-undelivered.log and says so at the end. Logging never fails or aborts a backup.
$script:LiveJob = $null
$LiveOffFile = Join-Path $Work "run-$PID.off"
$script:LiveSb = {
    param([string]$api, [string]$tok, [string]$logfile, [string]$offfile, [bool]$loop)
    # the `offset` the server put in a rejection body, or -1. $err = the ErrorRecord of Invoke-RestMethod
    # (PowerShell 7: ErrorDetails.Message holds the body; Windows PowerShell 5.1: read the response stream)
    function Get-RejectOffset($err) {
        try {
            $body = $null
            if ($err.ErrorDetails -and $err.ErrorDetails.Message) { $body = [string]$err.ErrorDetails.Message }
            elseif ($err.Exception -and $err.Exception.Response) {
                $sr = New-Object IO.StreamReader($err.Exception.Response.GetResponseStream())
                try { $body = $sr.ReadToEnd() } finally { $sr.Dispose() }
            }
            if ($body) {
                $o = $body | ConvertFrom-Json -ErrorAction Stop
                if ($null -ne $o.offset -and [int64]$o.offset -ge 0) { return [int64]$o.offset }
            }
        } catch { }
        return [int64]-1
    }
    $h = @{ 'X-Backup-Token' = $tok }
    $gaveFile = $offfile + '.gaveup'
    $fails = 0
    do {
        if ($loop) { Start-Sleep -Seconds 10 }
        if (Test-Path $gaveFile) { break }   # delivery was given up: the rest is kept locally
        try {
            $off = [int64]0
            if (Test-Path $offfile) { $t = (Get-Content -Path $offfile -Raw -ErrorAction SilentlyContinue); if ($t -match '^\s*(\d+)') { $off = [int64]$Matches[1] } }
            $fs = [IO.File]::Open($logfile, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
            try {
                $loops = 0
                while ($loops -lt 64) {
                    $loops++
                    $len = $fs.Length
                    if ($off -gt $len) { $off = $len }
                    if ($off -ge $len) { break }
                    $want = [int][Math]::Min(65536, $len - $off)
                    $buf = New-Object byte[] $want
                    $fs.Position = $off
                    $got = $fs.Read($buf, 0, $want)
                    if ($got -le 0) { break }
                    $cut = $got
                    if ($loop -or $got -ge 65536) {
                        $nl = [Array]::LastIndexOf($buf, [byte]10, $got - 1)
                        if ($nl -ge 0) { $cut = $nl + 1 } elseif ($loop) { break }   # one unfinished line: wait for its end
                    }
                    $text = [Text.Encoding]::UTF8.GetString($buf, 0, $cut)
                    $body = @{ token = $tok; offset = $off; chunk = $text } | ConvertTo-Json -Compress
                    try {
                        Invoke-RestMethod -Method Post -Uri "$api/backup/agent/log/" -Headers $h -TimeoutSec 20 `
                            -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body)) | Out-Null
                    } catch {
                        $fails++
                        $want2 = Get-RejectOffset $_
                        if ($want2 -ge 0) {
                            $off = [Math]::Min($want2, $len)   # resend from where the server says it is
                            Set-Content -Path $offfile -Value ([string]$off) -ErrorAction SilentlyContinue
                        }
                        if ($fails -ge 3) {
                            $dst = $offfile -replace '\.off$', '-undelivered.log'
                            try {
                                $fs.Position = $off
                                $out = [IO.File]::Open($dst, [IO.FileMode]::Create, [IO.FileAccess]::Write, [IO.FileShare]::Read)
                                try { $fs.CopyTo($out) } finally { $out.Dispose() }
                            } catch { }
                            Set-Content -Path $gaveFile -Value $dst -ErrorAction SilentlyContinue
                            $loop = $false
                        }
                        break   # nothing is dropped: the next tick resends from $off
                    }
                    $fails = 0
                    $off += $cut
                    Set-Content -Path $offfile -Value ([string]$off) -ErrorAction SilentlyContinue
                }
            } finally { $fs.Dispose() }
        } catch { }
    } while ($loop)
}
function Start-LiveFlusher {
    if ($Mode -ceq 'list' -or $Mode -ceq 'media') { return }   # a browse listing or a media scan has no log to stream
    # best effort: capture ONLY the job object, never an array; any failure just means no live log
    try {
        $job = @(Start-Job -ScriptBlock $script:LiveSb -ArgumentList $Api, $Token, $LogFile, $LiveOffFile, $true) |
            Where-Object { $_ -is [System.Management.Automation.Job] } | Select-Object -First 1
        if ($job -is [System.Management.Automation.Job]) { $script:LiveJob = $job }
    } catch { }
}
# Idempotent, quiet teardown: -Job is always named (a positional value binds to -Id), only a real
# Job object is touched, nothing is left running, nothing is thrown.
function Stop-BgJob($j) {
    if ($j -is [System.Management.Automation.Job]) {
        try { Stop-Job -Job $j -ErrorAction SilentlyContinue | Out-Null } catch { }
        try { Remove-Job -Job $j -Force -ErrorAction SilentlyContinue | Out-Null } catch { }
    }
}
function Stop-LiveFlusher {   # stop the job, then send the rest inline; call before the final report
    Stop-BgJob $script:LiveJob; $script:LiveJob = $null
    if ($Mode -cne 'list' -and $Mode -cne 'media') { try { & $script:LiveSb $Api $Token $LogFile $LiveOffFile $false } catch { } }
    $gave = $LiveOffFile + '.gaveup'
    if (Test-Path $gave) {
        $dst = $LiveOffFile -replace '\.off$', '-undelivered.log'
        try {   # the final lines too: everything from the last accepted offset on
            $o = [int64]0; $t = Get-Content -Path $LiveOffFile -Raw -ErrorAction SilentlyContinue; if ($t -match '^\s*(\d+)') { $o = [int64]$Matches[1] }
            $fs = [IO.File]::Open($LogFile, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
            try { if ($o -gt $fs.Length) { $o = 0 }; $fs.Position = $o; $out = [IO.File]::Create($dst); try { $fs.CopyTo($out) } finally { $out.Dispose() } } finally { $fs.Dispose() }
        } catch { }
        Write-Output "NOTE: the live log could not be delivered to the server (3 rejections in a row); the undelivered part of the log is in $dst. The backup itself was not affected."
        Remove-Item $gave -Force -ErrorAction SilentlyContinue
    }
}

function Report-Done([string]$status, [string]$message) {
    $act = 'finished'
    if (Test-Path $CancelFlag) {
        $by = ''
        try { $by = ([string](Get-Content -Path $CancelFlag -TotalCount 1 -ErrorAction SilentlyContinue) -replace '[^A-Za-z0-9._@ -]', '').Trim() } catch { }
        if (-not $by) { $by = 'an operator' }
        $at = $script:Phase; if (-not $at) { $at = 'start' }
        $status = 'cancelled'; $act = 'cancelled'
        $message = "cancelled by $by at $at (restic stopped, staging cleaned up)"
        Invoke-CancelUnlock
    } elseif ($status -eq 'error') { $act = 'failed' }
    Log "result: $status - $message"
    Send-Progress $act 100 $null $null $null $null
    Stop-LiveFlusher
    if ($Mode -cne 'backup') { Report-Read $status $message; $script:Reported = $true; return }
    $tail = (Get-Content -Path $LogFile -Tail 300 -ErrorAction SilentlyContinue) -join "`n"
    $body = @{
        phase            = 'done'
        status           = $status
        message          = $message
        bytes_added      = [int64]$script:Stats.bytes_added
        total_bytes      = [int64]$script:Stats.total_bytes
        files_new        = [int64]$script:Stats.files_new
        snapshots        = [int64]$script:Stats.snapshots
        snapshot_id      = $script:Stats.snapshot_id
        systemstate_snapshot_id = [string]$script:Stats.systemstate_snapshot_id
        systemstate_bytes = $script:Stats.systemstate_bytes
        systemstate_added = $script:Stats.systemstate_added
        duration_seconds = [int]((Get-Date) - $T0).TotalSeconds
        files_changed    = $script:Sum.files_changed
        files_unmodified = $script:Sum.files_unmodified
        files_deleted    = $script:Sum.files_deleted
        bytes_new_files  = $script:Sum.bytes_new_files
        bytes_removed    = $script:Sum.bytes_removed
        total_files      = $script:Sum.total_files
        diff_parent      = [string]$script:Sum.diff_parent
        warnings         = @($script:Warns)
        skipped          = @($script:Skipped)
        consistency_achieved = $script:Consistency
        snapshot_backend = $script:SnapBackend
        freeze_ms        = [int]$script:FreezeMs
        hook_results     = $script:HookResults
        docker_detected  = [bool]$script:DockerDetected
        docker_projects  = @($script:DockerProjects)
        docker_containers = [int]$script:DockerContainers
        volumes_seen     = @($script:VolumesSeen)
        wbadmin_available = [bool](Get-Command 'wbadmin.exe' -ErrorAction SilentlyContinue)
        log              = $tail
    } | ConvertTo-Json -Compress -Depth 5
    try {
        Invoke-RestMethod -Method Post -Uri "$Api/backup/agent/report/" -Headers $Headers `
            -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body)) | Out-Null
    } catch { Write-Output "could not post the result to ${Api}: $($_.Exception.Message)" }
    $script:Reported = $true
}

function Fail([string]$message) { Report-Done 'error' $message; throw 'RMMBACKUP-FAIL' }

function Get-Verified([string]$url, [string]$file, [string]$sha) {
    Invoke-WebRequest -Uri $url -OutFile $file -UseBasicParsing
    $got = (Get-FileHash -Algorithm SHA256 -Path $file).Hash.ToLower()
    if ($got -ne $sha.ToLower()) { Remove-Item $file -Force; Fail "checksum mismatch for $url ($got)" }
}

function Expand-One([string]$zip, [string]$member, [string]$dest) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $z = [IO.Compression.ZipFile]::OpenRead($zip)
    try {
        $e = $z.Entries | Where-Object { $_.FullName -eq $member } | Select-Object -First 1
        if (-not $e) { Fail "$member not found in $zip" }
        [IO.Compression.ZipFileExtensions]::ExtractToFile($e, $dest, $true)
    } finally { $z.Dispose() }
}

function Join-RepoPath([string[]]$parts) {
    ($parts | ForEach-Object { if ($_) { $_.Trim('/', '\') } } | Where-Object { $_ }) -join '/'
}

# After every external tool: if the operator pressed Stop, report cancelled and unwind (finally cleans up).
function Test-Cancelled {
    if ((Test-Path $CancelFlag) -and (-not $script:Reported)) { Fail 'cancelled by the operator' }
}

# restic was stopped: it normally unlocks the repository itself; if a lock survived the stop remove it once (stale locks only).
$script:UnlockDone = $false
function Invoke-CancelUnlock {
    if ($script:UnlockDone -or $Mode -cne 'backup' -or -not $Restic -or -not (Test-Path $Restic) -or -not $env:RESTIC_REPOSITORY) { return }
    $script:UnlockDone = $true
    try {
        $ua = @($ResticOpts + @('unlock')) | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }
        $up = Start-Process -FilePath $Restic -ArgumentList $ua -NoNewWindow -PassThru -RedirectStandardOutput (Join-Path $Work 'unlock.out') -RedirectStandardError (Join-Path $Work 'unlock.err')
        if (-not $up.WaitForExit(120000)) { try { $up.Kill() } catch { } }
        Add-Content -Path $LogFile -Value ('{0} restic unlock after the stop: exit {1}' -f (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'), $up.ExitCode) -Encoding UTF8
    } catch { }
    Remove-Item (Join-Path $Work 'unlock.out'), (Join-Path $Work 'unlock.err') -Force -ErrorAction SilentlyContinue
}

# Every 10 s ask the API whether the operator stopped this run; if so write the flag file (it holds who) and stop restic:
# first a polite close request, after ~16 s without an exit Stop-Process, repeated until the runner has unwound.
# Runs as a background job, stopped in 'finally'.
function Start-CancelPoller {
    $sb = {
        param([string]$api, [string]$tok, [string]$flag)
        $h = @{ 'X-Backup-Token' = $tok }
        $stop = $false
        $ticks = 0
        while ($true) {
            if ($stop) { Start-Sleep -Seconds 2 } else { Start-Sleep -Seconds 10 }
            if (-not $stop) {
                try {
                    $r = Invoke-RestMethod -Uri "$api/backup/agent/cancel/" -Headers $h -UseBasicParsing
                    if ($r.cancel -eq $true) { Set-Content -Path $flag -Value ([string]$r.by); $stop = $true }
                } catch { }
            }
            if ($stop) {
                $ticks++
                $procs = @(Get-Process -Name 'restic-*' -ErrorAction SilentlyContinue)
                if ($ticks -eq 1) { foreach ($p in $procs) { try { & taskkill.exe /PID $p.Id 2>&1 | Out-Null } catch { } } }
                elseif ($ticks -ge 8) { $procs | Stop-Process -Force -ErrorAction SilentlyContinue }
            }
        }
    }
    try {
        $job = @(Start-Job -ScriptBlock $sb -ArgumentList $Api, $Token, $CancelFlag) |
            Where-Object { $_ -is [System.Management.Automation.Job] } | Select-Object -First 1
        if ($job -is [System.Management.Automation.Job]) { $script:PollJob = $job }
    } catch { }
}

# Run an executable, append its stderr to the log, return stdout lines. Sets $script:LastExit.
function Invoke-Tool([string]$exe, [string[]]$arguments) {
    # PS 5.1 turns redirected native stderr into errors; under 'Stop' that would abort the run
    $ErrorActionPreference = 'Continue'
    $errFile = Join-Path $Work 'stderr.txt'
    # restic --json status lines are turned into live progress as they arrive and are not kept in the result
    $out = & $exe @arguments 2> $errFile | ForEach-Object {
        if (([string]$_).StartsWith('{"message_type":"status"')) { Write-ResticStatus ([string]$_) } else { $_ }
    }
    $script:LastExit = $LASTEXITCODE
    if (Test-Path $errFile) {
        Get-Content $errFile | Select-Object -Last 200 | ForEach-Object { Add-Content -Path $LogFile -Value $_ -Encoding UTF8 }
        Remove-Item $errFile -Force
    }
    Test-Cancelled
    return $out
}

# ---------------------------------------------------------------- consistency inputs
# Resolved from the job document once it is fetched (Resolve-Settings, below). Defaults until then.
$ConsMode = 'none'
$BackupType = 'files'
$IncludeState = $false
$AllDrives = $false
$SqlHooks = @()

# One setting: the agent's own environment (break-glass) wins, then the job document, then the default.
function Get-Setting([string]$name, [string]$default) {
    $e = [Environment]::GetEnvironmentVariable('RMM_BACKUP_' + $name.ToUpper())
    if ($e -and $e.Trim()) { return $e.Trim() }
    $prop = $J.PSObject.Properties['rmm_backup_' + $name.ToLower()]
    if ($prop -and $null -ne $prop.Value -and ([string]$prop.Value).Trim()) { return ([string]$prop.Value).Trim() }
    return $default
}
function Test-On([string]$v) { return (([string]$v).Trim().ToLower() -cin @('1', 'true', 'yes', 'on')) }

function Resolve-Settings {
    $script:ConsMode = (Get-Setting 'consistency' 'none').ToLower()
    if ($script:ConsMode -cnotin @('none', 'crash', 'app')) { $script:ConsMode = 'none' }
    $legacy = ([string]$env:RMM_BACKUP_IMAGE_MODE).Trim().ToLower()
    $map = @{ 'off' = 'files'; 'image' = 'image'; 'both' = 'both' }
    $bt = (Get-Setting 'backuptype' '').ToLower()
    if ($legacy -and $map.ContainsKey($legacy) -and -not ([string]$env:RMM_BACKUP_BACKUPTYPE).Trim()) { $bt = $map[$legacy] }
    if (-not $bt) { $bt = 'files' }
    if ($bt -cnotin @('files', 'systemstate', 'image', 'both')) { Fail "backup type must be files, image or both (got '$bt')" }
    $script:IncludeState = Test-On (Get-Setting 'include_systemstate' '0')
    if ($bt -ceq 'systemstate') { $bt = 'files'; $script:IncludeState = $true }   # legacy type value: files + the checkbox
    $script:BackupType = $bt
    $script:AllDrives = Test-On (Get-Setting 'all_drives' '0')
    $script:SqlHooks = @()
    $hooks = Get-Setting 'db_hooks' ''
    if ($hooks) {
        try {
            $script:SqlHooks = @(@($hooks | ConvertFrom-Json) | Where-Object { $_ -and $_.type -ceq 'sqlserver' })
        } catch { $script:SqlHooks = @(); Log "RMM_BACKUP_DB_HOOKS is not valid JSON, ignored: $($_.Exception.Message)" }
    }
}

# ---------------------------------------------------------------- removable / network media
# >>> media-enum
# ONE enumeration for the scan ("Scan now" in the web form) and for the backup run. Each volume is
# @{ kind = removable|network|fixed; path = 'E:\' or '\\srv\share'; device = remote path of a mapped drive; label; fs; size; free }
#   Win32_LogicalDisk DriveType 2 = removable, 3 = fixed, 4 = network; Get-SmbMapping adds the UNC of mapped drives and
#   connections that have no drive letter. Optical / RAM drives are not volumes here; an empty A: / B: floppy is skipped.
function ConvertTo-MediaVolumes($disks, $smb) {
    $out = @(); $byLetter = @{}
    foreach ($d in @($disks)) {
        $id = [string]$d.DeviceID
        if ($id -cnotmatch '^[A-Za-z]:$') { continue }
        $t = 0; try { $t = [int]$d.DriveType } catch { }
        if ($t -ne 2 -and $t -ne 3 -and $t -ne 4) { continue }
        $size = $null; if ($null -ne $d.Size) { $size = [int64]$d.Size }
        $free = $null; if ($null -ne $d.FreeSpace) { $free = [int64]$d.FreeSpace }
        if ($id -match '^[AaBb]:$' -and $t -eq 2 -and (-not $size)) { continue }   # an empty floppy drive
        $kind = 'fixed'; if ($t -eq 2) { $kind = 'removable' } elseif ($t -eq 4) { $kind = 'network' }
        $v = @{ kind = $kind; path = ($id.ToUpper() + '\'); device = [string]$d.ProviderName; label = [string]$d.VolumeName; fs = [string]$d.FileSystem; size = $size; free = $free }
        $byLetter[$id.ToUpper()] = $v
        $out += $v
    }
    foreach ($m in @($smb)) {
        $remote = [string]$m.RemotePath
        if (-not $remote) { continue }
        $st = [string]$m.Status; if ($st -and $st -cne 'OK') { continue }   # Unavailable / Disconnected connections are not connected
        $local = ([string]$m.LocalPath).ToUpper()
        if ($local -and $byLetter.ContainsKey($local)) {
            $e = $byLetter[$local]; if (-not $e.device) { $e.device = $remote }
            if ($e.kind -ceq 'fixed') { $e.kind = 'network' }
            continue
        }
        if ($local -cmatch '^[A-Z]:$') { $out += @{ kind = 'network'; path = ($local + '\'); device = $remote; label = ''; fs = 'SMB'; size = $null; free = $null }; continue }
        $dup = $false; foreach ($o in $out) { if ([string]$o.path -ieq $remote -or [string]$o.device -ieq $remote) { $dup = $true } }
        if (-not $dup) { $out += @{ kind = 'network'; path = $remote; device = $remote; label = ''; fs = 'SMB'; size = $null; free = $null } }
    }
    return $out
}
function Get-MediaVolumes {
    $disks = @(); try { $disks = @(Get-CimInstance -ClassName Win32_LogicalDisk -ErrorAction Stop) } catch { Note ('media: Win32_LogicalDisk failed: ' + $_.Exception.Message) }
    $smb = @(); try { $smb = @(Get-SmbMapping -ErrorAction Stop) } catch { }
    return @(ConvertTo-MediaVolumes $disks $smb)
}
function ConvertTo-MediaJson($vols) {
    $parts = @()
    foreach ($v in @($vols)) {
        $sz = 'null'; if ($null -ne $v.size) { $sz = [string][int64]$v.size }
        $fr = 'null'; if ($null -ne $v.free) { $fr = [string][int64]$v.free }
        $parts += ('{"kind":' + (Json-Str $v.kind) + ',"path":' + (Json-Str $v.path) + ',"device":' + (Json-Str $v.device) + ',"fs":' + (Json-Str $v.fs) +
            ',"size":' + $sz + ',"free":' + $fr + ',"label":' + (Json-Str $v.label) + '}')
    }
    return '[' + ($parts -join ',') + ']'
}
function Format-Bytes($n) {
    $b = [double]0; if ($null -ne $n) { $b = [double]$n }
    $u = @('B', 'KiB', 'MiB', 'GiB', 'TiB'); $i = 0
    while ($b -ge 1024 -and $i -lt 4) { $b = $b / 1024; $i++ }
    if ($i -eq 0) { return ('{0:N0} {1}' -f $b, $u[$i]) }
    return ('{0:N1} {1}' -f $b, $u[$i])
}
function Format-MediaRoot([string]$p) { return ([string]$p).TrimEnd('\').ToLower() }
# Select-Media <all|selected> <entries> <live volumes> [<repository path>]: which volumes this run reads. Returns
# @{ Incl = live removable/network volumes for the media pass; Fixed = selected fixed paths (they stay in the VSS pass);
#    Missing = entries not connected now (logged and skipped, never an error); Notes = log lines }.
# Match: drive root or UNC, case-insensitive; if only the label matches and exactly one live volume has it, that one.
function Select-Media([string]$mode, $entries, $live, [string]$repo) {
    $r = @{ Incl = @(); Fixed = @(); Missing = @(); Notes = @() }
    $cand = @()
    foreach ($v in @($live)) {
        if ($v.kind -cne 'removable' -and $v.kind -cne 'network') { continue }
        if ($repo -and (Format-MediaRoot $repo) -ceq (Format-MediaRoot $v.path)) { $r.Notes += ('media: ' + $v.path + ' not read: it is the backup repository'); continue }
        $cand += $v
    }
    if ($mode -ceq 'all') { $r.Incl = @($cand); return $r }
    foreach ($e in @($entries)) {
        $ep = [string]$e.path; if (-not $ep) { continue }
        if ([string]$e.kind -ceq 'fixed') { $r.Fixed += $ep; continue }
        $key = Format-MediaRoot $ep
        $hit = $null
        foreach ($v in $cand) { if ((Format-MediaRoot $v.path) -ceq $key) { $hit = $v; break } }
        if (-not $hit) { foreach ($v in $cand) { if ($v.device -and (Format-MediaRoot $v.device) -ceq $key) { $hit = $v; break } } }
        if (-not $hit -and [string]$e.label) {
            $same = @($cand | Where-Object { [string]$_.label -ieq [string]$e.label })
            if ($same.Count -eq 1) { $hit = $same[0]; $r.Notes += ('media: ' + $ep + ' is now ' + $hit.path + ' (matched by label ' + [string]$e.label + ')') }
        }
        if (-not $hit) { $r.Missing += $ep; $r.Notes += ('media: ' + $ep + $(if ([string]$e.label) { ' [' + [string]$e.label + ']' } else { '' }) + ' is not connected right now: skipped'); continue }
        $dup = $false; foreach ($i in $r.Incl) { if ((Format-MediaRoot $i.path) -ceq (Format-MediaRoot $hit.path)) { $dup = $true } }
        if (-not $dup) { $r.Incl += $hit }
    }
    return $r
}
# Get-MediaExcludes <roots> <never dirs> <job excludes>: the exclude list of the media pass. Names that are never backed up
# always; the runner folders / repository (which may sit on a medium) unless they are, or sit above, a root; the job's own
# excludes EXCEPT those that are, or sit above, a selected root (an exclude of E:\ or * must not swallow the chosen medium).
function Get-MediaExcludes([string[]]$roots, [string[]]$never, [string[]]$jobExcludes) {
    $out = @('pagefile.sys', 'hiberfil.sys', 'swapfile.sys', 'System Volume Information')
    foreach ($e in (@($never) + @($jobExcludes))) {
        $es = [string]$e; if (-not $es) { continue }
        $en = $es.TrimEnd('\').ToLower(); $drop = $false
        foreach ($rt in @($roots)) {
            $rn = ([string]$rt).TrimEnd('\').ToLower()
            if ($en -and ($rn -ceq $en -or $rn.StartsWith($en + '\'))) { $drop = $true }
            if ($rn -like $es.ToLower()) { $drop = $true }
        }
        if (-not $drop) { $out += $es }
    }
    return $out
}
# Get-MediaOutcome <status> <msg> <restic exit> [<detail>]: fold the media pass into the run result. Never silently ok, never an error.
function Get-MediaOutcome([string]$status, [string]$msg, [int]$rc, [string]$detail) {
    $w = ''
    if ($rc -eq 3) { $w = 'media backup: some files could not be read (restic exit 3)' }
    elseif ($rc -ne 0) { if (-not $detail) { $detail = "restic exit $rc" }; $w = "media backup failed: $detail" }
    if ($w) { if ($status -ceq 'ok') { $status = 'warn' }; $msg += '; ' + $w }
    return @{ status = $status; msg = $msg; warn = $w }
}
# <<< media-enum

# Run an external tool with stderr merged, under 'Continue' (PS 5.1 raises errors on native stderr).
function Invoke-Merged([string]$exe, [string[]]$arguments) {
    $o = & {
        $ErrorActionPreference = 'Continue'
        & $exe @arguments 2>&1
    }
    $script:LastExit = $LASTEXITCODE
    Test-Cancelled
    return @($o | ForEach-Object { "$_" })
}

# docker, stdout only: stderr is dropped (compose errors can quote values), nothing is logged
function Invoke-DockerQuiet([string[]]$arguments) {
    $o = & {
        $ErrorActionPreference = 'Continue'
        & docker @arguments 2>$null
    }
    $script:LastExit = $LASTEXITCODE
    return @($o | ForEach-Object { "$_" })
}

# Detected = docker CLI present and a daemon answering. Only directory names and counts are reported.
function Find-Docker {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { return }
    $names = @(Invoke-DockerQuiet @('ps', '-a', '--format', $script:FmtNames))
    if ($script:LastExit -ne 0) { return }
    $script:DockerDetected = $true
    $script:DockerContainers = @($names | Where-Object { $_ }).Count
    try {
        $ls = (Invoke-DockerQuiet @('compose', 'ls', '-a', '--format', 'json')) -join ''
        $seen = @{}
        foreach ($proj in @($ls | ConvertFrom-Json)) {
            $cfgs = [string]$proj.ConfigFiles
            $first = ($cfgs -split ',')[0].Trim()
            if (-not $first -or -not [IO.Path]::IsPathRooted($first)) { continue }
            $dir = Split-Path -Parent $first
            if ($seen.ContainsKey($dir) -or $script:DockerProjects.Count -ge 50) { continue }
            $seen[$dir] = $true
            $script:DockerProjects += $dir
            $script:DockerFiles += $cfgs
        }
    } catch { }
    Log "docker detected: $($script:DockerProjects.Count) compose project(s), $($script:DockerContainers) container(s)"
}

# Export of the docker configuration. compose config expands env values (secrets): it goes only into
# the restic repository and is never read back or logged.
function Export-Docker {
    $d = $script:DockerExport
    Remove-Item -LiteralPath $d -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Path (Join-Path $d 'docker-compose-config') -Force | Out-Null
    $ids = @(Invoke-DockerQuiet @('ps', '-aq') | Where-Object { $_ })
    $inspect = if ($ids.Count -gt 0) { Invoke-DockerQuiet (@('inspect') + $ids) } else { @('[]') }
    [IO.File]::WriteAllLines((Join-Path $d 'docker-inspect.json'), [string[]]$inspect)
    [IO.File]::WriteAllLines((Join-Path $d 'docker-images.txt'), [string[]]@(Invoke-DockerQuiet @('images', '--format', $script:FmtImages)))
    [IO.File]::WriteAllLines((Join-Path $d 'docker-volumes.txt'), [string[]]@(Invoke-DockerQuiet @('volume', 'ls', '--format', $script:FmtNames)))
    for ($i = 0; $i -lt $script:DockerProjects.Count; $i++) {
        $p = $script:DockerProjects[$i]
        $dargs = @('compose')
        foreach ($f in @(($script:DockerFiles[$i]) -split ',')) {
            $f = $f.Trim()
            if ($f -and (Test-Path -LiteralPath $f -PathType Leaf)) { $dargs += @('-f', $f) }
        }
        if ($dargs.Count -eq 1) {
            foreach ($n in @('compose.yml', 'compose.yaml', 'docker-compose.yml')) {
                $f = Join-Path $p $n
                if (Test-Path -LiteralPath $f -PathType Leaf) { $dargs += @('-f', $f); break }
            }
        }
        if ($dargs.Count -eq 1) { continue }
        $name = ($p -replace '[^A-Za-z0-9._-]', '_')
        $cfg = Invoke-DockerQuiet ($dargs + @('config'))
        if ($script:LastExit -eq 0) { [IO.File]::WriteAllLines((Join-Path $d "docker-compose-config\$name.yml"), [string[]]$cfg) }
        else { Log "docker export: compose config failed for $p" }
    }
}

function Remove-DockerExport {
    if (Test-Path -LiteralPath $script:DockerExport) { Remove-Item -LiteralPath $script:DockerExport -Recurse -Force -ErrorAction SilentlyContinue }
}

# Local fixed volumes as objects (Drive like 'E:', Free and Size in bytes).
function Get-LocalVolumes {
    # DriveType 3 = local fixed disk; a drive letter is required (no UNC, no optical, removable or network drive)
    foreach ($d in @(Get-CimInstance -ClassName Win32_LogicalDisk | Where-Object { $_.DriveType -eq 3 -and ([string]$_.DeviceID) -cmatch '^[A-Za-z]:$' })) {
        [pscustomobject]@{ Drive = [string]$d.DeviceID; Free = [int64]$d.FreeSpace; Size = [int64]$d.Size; Fs = [string]$d.FileSystem }
    }
}

# True for a path that is never backed up: this runner's folders, the repository, Windows\Temp, the
# page / hibernation / swap files. The same list goes into restic's exclude file.
function Test-NeverPath([string]$p) {
    $n = ([string]$p).TrimEnd('\').ToLower()
    foreach ($e in @($script:NeverDirs)) {
        $el = ([string]$e).TrimEnd('\').ToLower()
        if ($el -and ($n -ceq $el -or $n.StartsWith($el + '\'))) { return $true }
    }
    $leaf = [IO.Path]::GetFileName($n)
    return ($leaf -cin @('pagefile.sys', 'hiberfil.sys', 'swapfile.sys'))
}

# Source volumes of the job paths (drive letters like 'C:').
function Get-SourceDrives([string[]]$list) {
    $r = @()
    foreach ($p in $list) {
        $root = [IO.Path]::GetPathRoot([string]$p)
        if ($root -and $root.Length -ge 2 -and $root[1] -eq ':') { $r += $root.Substring(0, 2).ToUpper() }
    }
    return @($r | Select-Object -Unique)
}

# Pick the local volume with the most free space that is not excluded and has at least $need bytes.
function Find-Staging([int64]$need, [string[]]$exclude, [bool]$noWsb) {
    $best = $null
    foreach ($v in @(Get-LocalVolumes)) {
        if ($exclude -contains $v.Drive.ToUpper()) { continue }
        if ($noWsb -and (Test-Path -LiteralPath ($v.Drive + '\WindowsImageBackup'))) { continue }
        if ($v.Free -lt $need) { continue }
        if (-not $best -or $v.Free -gt $best.Free) { $best = $v }
    }
    return $best
}

function Protect-Dir([string]$dir, [string[]]$extraGrants) {
    $a = @($dir, '/inheritance:r', '/grant:r', 'SYSTEM:(OI)(CI)F', 'Administrators:(OI)(CI)F')
    foreach ($g in $extraGrants) { if ($g) { $a += @('/grant', $g) } }
    Invoke-Merged 'icacls.exe' $a | Out-Null
}

# ---- VSS writers. Only a writer whose state starts with 'Failed' (Failed, Failed at prewrite / postwrite ...) is a failure.
# 'Waiting for completion' / 'Waiting for prepare' are transient: the set is re-queried up to 3 times (5 s apart) before
# deciding. Every writer's name, state and last error (vssadmin prints the last error text, not the HRESULT) is logged.
$script:VssChecked = $false
$script:VssWarned = $false
$script:VssFailed = $false
$script:VssWriters = @()
function Get-VssWriterList([string[]]$lines) {
    $r = @(); $cur = $null
    foreach ($l in $lines) {
        if ($l -cmatch "^\s*Writer name: '(.*)'") { $cur = @{ name = $Matches[1]; state = ''; hr = '' }; $r += $cur; continue }
        if (-not $cur) { continue }
        if ($l -cmatch '^\s*State: \[\d+\] (.*)$') { $cur.state = $Matches[1].Trim(); continue }
        if ($l -cmatch '^\s*Last error: (.*)$') { $cur.hr = $Matches[1].Trim(); continue }
    }
    return @($r | Where-Object { $_.state })
}
function Test-VssWriters {
    if ($script:VssChecked) { return [bool]$script:VssFailed }   # once per run: the system-state pass reuses the file pass's answer
    $script:VssChecked = $true
    $failed = $false
    try {
        $list = @(); $bad = @()
        for ($try = 0; $try -le 3; $try++) {
            $lines = Invoke-Merged 'vssadmin.exe' @('list', 'writers')
            $list = @(Get-VssWriterList $lines)
            $bad = @($list | Where-Object { $_.state -cmatch '^Failed' })
            $trans = @($list | Where-Object { $_.state -cmatch '^Waiting' })
            if ($list.Count -eq 0) { Note ('vssadmin list writers: no writer state could be read: ' + (($lines | Select-Object -First 3) -join ' | ')); break }
            if ($bad.Count -gt 0 -or $trans.Count -eq 0 -or $try -eq 3) { break }
            Note ("VSS writers: $($trans.Count) in a transient state (" + (($trans | ForEach-Object { $_.name + ': ' + $_.state }) -join '; ') + "); re-query $($try + 1) of 3 in 5 s")
            Start-Sleep -Seconds 5
        }
        $script:VssWriters = @($list | ForEach-Object { @{ name = $_.name; state = $_.state; hr = $_.hr } })
        $sql = ''
        foreach ($w in $list) {
            if ($w.name -ceq 'SqlServerWriter') { $sql = $w.state }
            if ($w.state -cmatch '^Failed') { Note "VSS writer FAILED: $($w.name) - $($w.state) (hr/last error: $($w.hr))" }
            else { Note "VSS writer: $($w.name) - $($w.state) (hr/last error: $($w.hr))" }
        }
        $failed = ($bad.Count -gt 0)
        if ($list.Count -gt 0) {
            $ev = (($list | ForEach-Object { $_.name + '=' + $_.state + ' (' + $_.hr + ')' }) -join '; ')
            if ($failed) { Note "check vss_writers: warn - evidence: $ev" } else { Note "check vss_writers: pass - evidence: $ev" }
        }
        if ($list.Count -gt 0 -and $SqlHooks.Count -gt 0 -and -not $sql) { Note 'VSS: SqlServerWriter is not listed although SQL Server hooks are configured' }
        elseif ($sql -and $sql -cnotmatch '^Stable') { Note "VSS: SqlServerWriter is not Stable ($sql)" }
    } catch { Note "vssadmin list writers failed: $($_.Exception.Message)" }
    $script:VssFailed = [bool]$failed
    return [bool]$failed
}

function Find-SqlCmd {
    $c = Get-Command 'sqlcmd.exe' -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $pf = $env:ProgramFiles
    $f = Get-ChildItem -Path @("$pf\Microsoft SQL Server\Client SDK\ODBC\*\Tools\Binn\sqlcmd.exe", "$pf\Microsoft SQL Server\*\Tools\Binn\sqlcmd.exe") `
        -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
    if ($f) { return $f.FullName }
    return $null
}

# One T-SQL batch through sqlcmd -E (SYSTEM needs sysadmin on the instance). Sets $script:LastExit.
function Invoke-Sql([string]$exe, [string]$inst, [string]$query) {
    $qf = Join-Path $Work 'rmm-query.sql'
    [IO.File]::WriteAllText($qf, $query, (New-Object Text.UTF8Encoding($false)))
    $a = @('-E', '-b', '-l', '30', '-h', '-1', '-W')
    if ($inst) { $a += @('-S', $inst) }
    $a += @('-i', $qf)
    $o = Invoke-Tool $exe $a
    Remove-Item $qf -Force -ErrorAction SilentlyContinue
    return @($o | ForEach-Object { "$_" })
}

function Set-HookResult([string]$name, [string]$value) { $script:HookResults[$name] = $value }

# BACKUP DATABASE (COPY_ONLY: the client's log chain is untouched) + RESTORE VERIFYONLY.
function Invoke-SqlHook($h, [string[]]$srcDrives) {
    $db = [string]$h.database
    $hook = 'sqlserver:' + $db
    Set-HookResult $hook 'failed'
    if (-not $db -or $db -cnotmatch '^[A-Za-z0-9_ .-]+$') {
        Log "SQL hook '$db': empty or unsupported database name (allowed: letters, digits, space, _ . -)"; return
    }
    $inst = [string]$h.instance
    if ($inst -and $inst -cnotmatch '^[A-Za-z0-9_.\\-]+$') { Log "SQL hook '$db': unsupported instance name"; return }
    $sqlcmd = Find-SqlCmd
    if (-not $sqlcmd) { Log "SQL hook '$db': sqlcmd.exe not found on this host"; return }

    # size estimate: all files of the database, plus 10 percent
    $q = 'SET NOCOUNT ON; SELECT CAST(SUM(CAST(size AS bigint)) * 8192 AS bigint) FROM sys.master_files WHERE database_id ' +
        "= DB_ID(N'$db');"
    $o = Invoke-Sql $sqlcmd $inst $q
    $est = $o | Where-Object { $_ -cmatch '^\d+$' } | Select-Object -Last 1
    if ($script:LastExit -ne 0 -or -not $est) {
        Log "SQL hook '$db': could not read the database size (database missing or no sysadmin for SYSTEM?): $((@($o) | Select-Object -Last 3) -join ' | ')"; return
    }
    $need = [int64]([double]$est * 1.1)

    if (-not $script:SqlStageDir) {
        $st = Find-Staging $need $srcDrives $false
        if (-not $st) {
            Log "SQL hook '$db': no local volume besides the backup source volumes has $need bytes free (database size plus 10 percent)"; return
        }
        $dir = Join-Path ($st.Drive + '\') 'RMMBackupStaging\sql'
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        # the SQL Server service account writes the .bak, so it needs access to the folder
        $grants = @()
        $n = ($inst -split '\\') | Select-Object -Last 1
        if (-not $n -or $n -ceq 'MSSQLSERVER') { $svcName = 'MSSQLSERVER' } else { $svcName = 'MSSQL$' + $n }
        $svc = Get-CimInstance -ClassName Win32_Service | Where-Object { $_.Name -eq $svcName } | Select-Object -First 1
        if ($svc -and $svc.StartName -and $svc.StartName -ne 'LocalSystem') { $grants += ($svc.StartName + ':(OI)(CI)M') }
        Protect-Dir $dir $grants
        $script:SqlStageDir = $dir
    } else {
        $drv = (Split-Path -Qualifier $script:SqlStageDir).ToUpper()
        $free = (@(Get-LocalVolumes) | Where-Object { $_.Drive.ToUpper() -eq $drv } | Select-Object -First 1).Free
        if ([int64]$free -lt $need) { Log "SQL hook '$db': staging volume $drv has $free bytes free, needs $need"; return }
    }
    $bak = Join-Path $script:SqlStageDir ($db + '.bak')

    Log "SQL hook '$db': BACKUP DATABASE (COPY_ONLY) to $bak"
    $o = Invoke-Sql $sqlcmd $inst ("BACKUP DATABASE [$db] TO DISK = N'$bak' WITH COPY_ONLY, CHECKSUM, COMPRESSION, INIT;")
    $o | Select-Object -Last 8 | ForEach-Object { Log "  sqlcmd: $_" }
    if ($script:LastExit -ne 0 -or -not (Test-Path -LiteralPath $bak)) { Log "SQL hook '$db': BACKUP DATABASE failed"; return }

    $o = Invoke-Sql $sqlcmd $inst ("RESTORE VERIFYONLY FROM DISK = N'$bak' WITH CHECKSUM;")
    $o | Select-Object -Last 4 | ForEach-Object { Log "  sqlcmd: $_" }
    if ($script:LastExit -ne 0) { Log "SQL hook '$db': RESTORE VERIFYONLY failed"; return }
    Set-HookResult $hook 'ok'
    Log "SQL hook '$db': backup and verify ok"
}

function Remove-SqlStaging {
    if ($script:SqlStageDir -and (Test-Path -LiteralPath $script:SqlStageDir)) {
        Get-ChildItem -LiteralPath $script:SqlStageDir -Filter '*.bak' -File -ErrorAction SilentlyContinue |
            Remove-Item -Force -ErrorAction SilentlyContinue
    }
}

function Remove-WsbDir {
    if ($script:WsbDir -and (Test-Path -LiteralPath $script:WsbDir)) {
        Remove-Item -LiteralPath $script:WsbDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    $script:WsbDir = ''
}

# restic backup of one folder (system state or image staging); returns $true on success.
function Get-JobTag {
    $id = Get-Setting 'job_id' ''
    if ($id -cmatch '^[0-9]+$') { return @('--tag', "job-$id") }
    return @()
}
function Send-Folder([string]$dir, [string]$kind) {
    $a = @('backup', '--json', '--host', $J.host, '--tag', 'rmm-backup', '--tag', "run-$($J.run_id)") + @(Get-JobTag) + @('--tag', $kind)
    if ([int]$J.limit_upload_kib -gt 0) { $a += @('--limit-upload', [string]$J.limit_upload_kib) }
    $a += $dir
    Note "uploading $dir through restic (tag $kind)"
    if ($kind -cne 'image' -and $kind -cne 'systemstate') { Set-Target $dir $true }
    elseif (-not $script:TgtFixed) { Set-Target ([string]$env:SystemDrive + '\') $true }
    else { $script:TgtT0 = Get-Date; $script:TgtD0 = 0; $script:PrevT = $null; $script:PrevD = [int64]0 }
    Set-Phase "uploading $kind"
    $o = Invoke-Restic $a
    $rc = $script:LastExit
    $o | Where-Object { $_ -match '"message_type":"error"' } | Select-Object -First 10 | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
    $sm = $o | Where-Object { $_ -match '"message_type":"summary"' } | Select-Object -Last 1
    if ($sm) {
        $x = $sm | ConvertFrom-Json
        $add = $x.data_added; if ($null -ne $x.data_added_packed) { $add = $x.data_added_packed }
        $script:Stats.bytes_added = [int64]$script:Stats.bytes_added + [int64]$add
        $script:Stats.total_bytes = [int64]$script:Stats.total_bytes + [int64]$x.total_bytes_processed
        if ($x.snapshot_id -and -not $script:Stats.snapshot_id) { $script:Stats.snapshot_id = [string]$x.snapshot_id }
        if ($kind -ceq 'systemstate' -and $x.snapshot_id) {
            # the system-state snapshot's own numbers (the totals above add every snapshot of the run)
            $script:Stats.systemstate_snapshot_id = [string]$x.snapshot_id
            $script:Stats.systemstate_bytes = [int64]$x.total_bytes_processed
            $script:Stats.systemstate_added = [int64]$add
        }
    }
    return [bool]($rc -eq 0 -or $rc -eq 3)
}

# wbadmin step: kind is 'systemstate' or 'image'. Never installs anything; records failures in StepErrors.
function Invoke-Wbadmin([string]$kind, [string[]]$srcDrives) {
    Set-Phase "$kind pass (wbadmin)"
    $hook = 'wbadmin:' + $kind
    Set-HookResult $hook 'failed'
    $wb = Get-Command 'wbadmin.exe' -ErrorAction SilentlyContinue
    if (-not $wb) {
        $script:StepErrors += "$kind skipped: wbadmin.exe not found - the Windows Server Backup feature is not installed on this host (nothing was installed)"
        Log $script:StepErrors[-1]; return
    }
    $sys = ([string]$env:SystemDrive).ToUpper()
    $need = 0
    if ($kind -ceq 'image') {
        $sv = @(Get-LocalVolumes) | Where-Object { $_.Drive.ToUpper() -eq $sys } | Select-Object -First 1
        if (-not $sv) { $script:StepErrors += "image skipped: cannot read the size of the system volume $sys"; Log $script:StepErrors[-1]; return }
        $need = [int64](([double]($sv.Size - $sv.Free)) * 1.1)
    }
    $st = Find-Staging $need (@($srcDrives) + @($sys)) $true
    if (-not $st) {
        $script:StepErrors += "$kind skipped: no local volume (not a backup source, not $sys, no existing WindowsImageBackup folder) has $need bytes free for the staging copy (used size of the critical volumes plus 10 percent)"
        Log $script:StepErrors[-1]; return
    }
    $target = $st.Drive
    Set-Target ($sys + '\') $true   # wbadmin reads the system volume; the upload that follows keeps this target
    if ($kind -ceq 'image') {
        $wa = @('start', 'backup', '-allCritical', ('-include:' + $sys), ('-backupTarget:' + $target), '-vssCopy', '-quiet')
    } else {
        $wa = @('start', 'systemstatebackup', ('-backupTarget:' + $target), '-quiet')
    }
    $script:WsbDir = $target + '\WindowsImageBackup'
    Log "wbadmin $kind to $target (staging free $($st.Free) bytes, need about $need)"
    $o = Invoke-Tool $wb.Source $wa
    $wrc = $script:LastExit
    @($o) | Select-Object -Last 25 | ForEach-Object { Log "  wbadmin: $_" }
    if ($wrc -ne 0) {
        $script:StepErrors += "wbadmin $kind failed (exit $wrc) - see log"; Log $script:StepErrors[-1]
        Remove-WsbDir; return
    }
    if (-not (Test-Path -LiteralPath $script:WsbDir)) {
        $script:StepErrors += "wbadmin $kind reported success but $($script:WsbDir) was not found"; Log $script:StepErrors[-1]; return
    }
    if (Send-Folder $script:WsbDir $kind) {
        Set-HookResult $hook 'ok'
    } else {
        $script:StepErrors += "restic upload of the $kind backup failed - see log"; Log $script:StepErrors[-1]
    }
    Remove-WsbDir
}

# ---------------------------------------------------------------- file-based system state (no wbadmin, nothing installed)
# Runs on a shadow copy of the system volume taken by this runner (restic's own --use-fs-snapshot copy is private to restic
# and gone when it ends), so the registry hives are point-in-time. Never reads the live registry.
$script:SsDir = ''
$script:SsShadowId = ''
$script:SsLink = ''
$script:SsEspLetter = ''
$script:StateFatal = $false
$script:StateNote = ''
$script:KeepSs = ''
$script:SsEspPart = $null

function Test-DcHost([string]$root) {
    # a domain controller: the NTDS service exists AND ntds.dit exists (looked up in the snapshot root)
    $svc = Get-Service -Name 'NTDS' -ErrorAction SilentlyContinue
    return [bool]($svc -and (Test-Path -LiteralPath (Join-Path $root 'Windows\NTDS\ntds.dit')))
}

# Components absent although expected on this host. Groups: one present member satisfies the group (BIOS C:\Boot or the ESP).
function Get-SsMissing($comps) {
    $m = @()
    foreach ($g in @($comps | ForEach-Object { $_.group } | Select-Object -Unique)) {
        $members = @($comps | Where-Object { $_.group -ceq $g })
        $expected = @($members | Where-Object { $_.expected }).Count -gt 0
        $present = @($members | Where-Object { $_.present }).Count -gt 0
        if ($expected -and -not $present) { $m += $g }
    }
    return @($m)
}

function Get-DirStat([string]$p) {
    $f = [int64]0; $b = [int64]0
    if (Test-Path -LiteralPath $p -PathType Leaf) { return @{ files = 1; bytes = [int64](Get-Item -LiteralPath $p -Force).Length } }
    foreach ($x in @(Get-ChildItem -LiteralPath $p -Recurse -Force -File -ErrorAction SilentlyContinue)) { $f++; $b += [int64]$x.Length }
    return @{ files = $f; bytes = $b }
}

# ESE database header: dbstate is a 32-bit value at offset 52 (1 just created, 2 dirty shutdown, 3 clean shutdown, 4 being converted, 5 force detach)
function Get-EseDbState([string]$file) {
    try {
        $fs = [IO.File]::Open($file, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
        try { $buf = New-Object byte[] 64; [void]$fs.Read($buf, 0, 64) } finally { $fs.Dispose() }
        $v = [BitConverter]::ToInt32($buf, 52)
        $names = @{ 1 = 'just_created'; 2 = 'dirty_shutdown'; 3 = 'clean_shutdown'; 4 = 'being_converted'; 5 = 'force_detach' }
        if ($names.ContainsKey($v)) { return $names[$v] }
        return "unknown($v)"
    } catch { return 'unknown' }
}

function Copy-SsTree([string]$src, [string]$dst) {
    New-Item -ItemType Directory -Path $dst -Force | Out-Null
    $o = Invoke-Merged 'robocopy.exe' @($src, $dst, '/E', '/B', '/COPY:DAT', '/DCOPY:T', '/R:1', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS', '/NP')
    if ($script:LastExit -ge 8) { throw "robocopy exit $($script:LastExit): $((@($o) | Select-Object -Last 2) -join ' | ')" }
}

function New-SsShadow {
    Set-Phase 'VSS shadow copy (system state)'
    $vol = ([string]$env:SystemDrive) + '\'
    $res = Invoke-CimMethod -ClassName Win32_ShadowCopy -MethodName Create -Arguments @{ Volume = $vol; Context = 'ClientAccessible' }
    if ([int]$res.ReturnValue -ne 0) { throw "Win32_ShadowCopy.Create returned $($res.ReturnValue)" }
    $script:SsShadowId = [string]$res.ShadowID
    $sc = Get-CimInstance -ClassName Win32_ShadowCopy | Where-Object { $_.ID -eq $script:SsShadowId } | Select-Object -First 1
    if (-not $sc -or -not $sc.DeviceObject) { throw 'the new shadow copy was not found' }
    $link = Join-Path $Work 'ss-shadow'
    Invoke-Merged 'cmd.exe' @('/c', 'rmdir', ('"' + $link + '"')) | Out-Null
    $o = Invoke-Merged 'cmd.exe' @('/c', 'mklink', '/d', ('"' + $link + '"'), ('"' + [string]$sc.DeviceObject + '\"'))
    if (-not (Test-Path -LiteralPath (Join-Path $link 'Windows\System32\config'))) { throw "cannot open the shadow copy: $((@($o) | Select-Object -Last 2) -join ' | ')" }
    $script:SsLink = $link
    Note "system state: shadow copy $($script:SsShadowId) of $vol opened at $link"
    return [string]$link
}

function Remove-SsShadow {
    if ($script:SsLink) { Invoke-Merged 'cmd.exe' @('/c', 'rmdir', ('"' + $script:SsLink + '"')) | Out-Null; $script:SsLink = '' }
    if ($script:SsShadowId) {
        try { Get-CimInstance -ClassName Win32_ShadowCopy | Where-Object { $_.ID -eq $script:SsShadowId } | Remove-CimInstance -ErrorAction SilentlyContinue } catch { }
        $script:SsShadowId = ''
    }
    if ($script:SsEspLetter) {
        try { Invoke-Merged 'mountvol.exe' @(($script:SsEspLetter + ':'), '/D') | Out-Null } catch { }
        $script:SsEspLetter = ''
    }
}
function Remove-SsStaging {
    if ($script:SsDir -and (Test-Path -LiteralPath $script:SsDir)) { Remove-Item -LiteralPath $script:SsDir -Recurse -Force -ErrorAction SilentlyContinue }
    $script:SsDir = ''
}

# Hive copy from the shadow: file + its .LOG1/.LOG2 (needed to replay the hive). The copy must start with 'regf'.
function Copy-SsHive([string]$srcFile, [string]$dstFile) {
    Copy-Item -LiteralPath $srcFile -Destination $dstFile -Force -ErrorAction Stop
    foreach ($ext in @('.LOG1', '.LOG2')) {
        if (Test-Path -LiteralPath ($srcFile + $ext)) { Copy-Item -LiteralPath ($srcFile + $ext) -Destination ($dstFile + $ext) -Force -ErrorAction SilentlyContinue }
    }
    $fs = [IO.File]::Open($dstFile, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
    try { $h = New-Object byte[] 4; [void]$fs.Read($h, 0, 4); $len = $fs.Length } finally { $fs.Dispose() }
    if ($len -le 0 -or [Text.Encoding]::ASCII.GetString($h) -cne 'regf') { throw "$dstFile is not a registry hive after the copy" }
    return [int64]$len
}

# The collector. Returns the manifest hashtable; sets $script:StateFatal when the registry export failed.
function Export-SystemState([string]$stage, [string]$root) {
    $comps = @()
    $cfg = Join-Path $root 'Windows\System32\config'
    $regDir = Join-Path $stage 'registry'
    New-Item -ItemType Directory -Path (Join-Path $regDir 'users') -Force | Out-Null
    $isDc = Test-DcHost $root
    $svcHas = { param($n) [bool](Get-Service -Name $n -ErrorAction SilentlyContinue) }

    Set-Phase 'registry export'
    # 1. registry hives from the shadow copy (the one component whose absence makes the state useless)
    $regErr = @(); $regBytes = [int64]0; $regFiles = 0
    foreach ($n in @('SYSTEM', 'SOFTWARE', 'SAM', 'SECURITY', 'DEFAULT')) {
        try { $regBytes += (Copy-SsHive (Join-Path $cfg $n) (Join-Path $regDir ($n + '.HIVE'))); $regFiles++ }
        catch { $regErr += "$n : $($_.Exception.Message)"; Note "system state: registry hive $n FAILED: $($_.Exception.Message)" }
    }
    $comps += @{ name = 'registry_hives'; group = 'registry_hives'; expected = $true; present = ($regErr.Count -eq 0); files = $regFiles; bytes = $regBytes
        reason = $(if ($regErr.Count -gt 0) { 'export failed: ' + ($regErr -join '; ') } else { '' }); source = 'shadow copy' }
    if ($regErr.Count -gt 0) { $script:StateFatal = $true }
    $uErr = 0; $uFiles = 0; $uBytes = [int64]0
    foreach ($u in @(Get-ChildItem -LiteralPath (Join-Path $root 'Users') -Directory -Force -ErrorAction SilentlyContinue)) {
        $nt = Join-Path $u.FullName 'NTUSER.DAT'
        if (-not (Test-Path -LiteralPath $nt -ErrorAction SilentlyContinue)) { continue }
        try { $uBytes += (Copy-SsHive $nt (Join-Path $regDir ('users\' + $u.Name + '.NTUSER.DAT'))); $uFiles++ }
        catch { $uErr++; Note "system state: NTUSER.DAT of $($u.Name) not copied: $($_.Exception.Message)" }
    }
    $comps += @{ name = 'registry_user_hives'; group = 'registry_user_hives'; expected = $false; present = ($uFiles -gt 0); files = $uFiles; bytes = $uBytes
        reason = $(if ($uFiles -eq 0) { 'no user profile hive found' } elseif ($uErr -gt 0) { "$uErr profile hive(s) could not be copied" } else { '' }); source = 'shadow copy' }
    Note "system state: registry $regFiles hive(s) $regBytes bytes, $uFiles user hive(s)"

    if ($isDc) { Set-Phase 'AD DS export' }
    # 2. Active Directory (only on a domain controller). ntdsutil is NOT run.
    $ntds = @{ name = 'ntds'; group = 'ntds'; expected = $isDc; present = $false; files = 0; bytes = [int64]0; reason = ''; source = 'shadow copy' }
    if (-not $isDc) { $ntds.reason = 'not a domain controller (NTDS service and ntds.dit not both present)' }
    else {
        try {
            $nsrc = Join-Path $root 'Windows\NTDS'; $ndst = Join-Path $stage 'ntds'
            New-Item -ItemType Directory -Path $ndst -Force | Out-Null
            Copy-Item -LiteralPath (Join-Path $nsrc 'ntds.dit') -Destination $ndst -Force -ErrorAction Stop
            foreach ($pat in @('edb*.log', 'edb*.jrs', 'edb.chk')) {
                foreach ($f in @(Get-ChildItem -Path (Join-Path $nsrc $pat) -File -Force -ErrorAction SilentlyContinue)) { Copy-Item -LiteralPath $f.FullName -Destination $ndst -Force -ErrorAction SilentlyContinue }
            }
            $st = Get-EseDbState (Join-Path $ndst 'ntds.dit')
            $d = Get-DirStat $ndst
            $ntds.present = $true; $ntds.files = $d.files; $ntds.bytes = $d.bytes; $ntds.db_state = $st
            $ntds.note = $(if ($st -ceq 'clean_shutdown') { 'directory database was cleanly shut down' } else { "directory database state: $st (a snapshot of a running DC is normally dirty; the edb logs are included for replay)" })
            Note "system state: AD DS ntds.dit copied ($($d.bytes) bytes), $($ntds.note)"
        } catch { $ntds.reason = 'copy failed: ' + $_.Exception.Message; Note "system state: AD DS copy FAILED: $($_.Exception.Message)" }
    }
    $comps += $ntds

    # 3. the other components, each only when present
    $defs = @(
        @{ name = 'sysvol'; rel = 'Windows\SYSVOL'; dst = 'sysvol'; exp = $isDc; why = 'not a domain controller' },
        @{ name = 'com_plus_registration'; rel = 'Windows\registration'; dst = 'registration'; exp = $true },
        @{ name = 'wmi_repository'; rel = 'Windows\System32\wbem\Repository'; dst = 'wbem-repository'; exp = $true },
        @{ name = 'certlog'; rel = 'Windows\System32\CertLog'; dst = 'certlog'; svc = 'CertSvc'; why = 'Certificate Services not installed' },
        @{ name = 'dhcp'; rel = 'Windows\System32\dhcp'; dst = 'dhcp'; svc = 'DHCPServer'; why = 'DHCP Server not installed' },
        @{ name = 'dfsr'; rel = 'Windows\System32\DFSR'; dst = 'dfsr'; svc = 'DFSR'; why = 'DFS Replication not running' },
        @{ name = 'iis_config'; rel = 'Windows\System32\inetsrv\config'; dst = 'inetsrv-config'; svc = 'W3SVC'; why = 'IIS not installed' },
        @{ name = 'scheduled_tasks'; rel = 'Windows\System32\Tasks'; dst = 'tasks'; exp = $true }
    )
    foreach ($df in $defs) {
        $exp = [bool]$df.exp
        if ($df.svc) { $exp = (& $svcHas $df.svc) }
        $c = @{ name = $df.name; group = $df.name; expected = $exp; present = $false; files = 0; bytes = [int64]0; reason = ''; source = 'shadow copy' }
        $src = Join-Path $root $df.rel
        if (-not (Test-Path -LiteralPath $src)) { $c.reason = $(if ($df.why -and -not $exp) { $df.why } else { 'not present on this host' }) }
        else {
            try { Copy-SsTree $src (Join-Path $stage $df.dst); $d = Get-DirStat (Join-Path $stage $df.dst); $c.present = $true; $c.files = $d.files; $c.bytes = $d.bytes }
            catch { $c.reason = 'copy failed: ' + $_.Exception.Message; Note "system state: $($df.name) copy FAILED: $($_.Exception.Message)" }
        }
        $comps += $c
    }
    # cluster hive (HKLM\Cluster is loaded from Windows\Cluster\CLUSDB)
    $cl = @{ name = 'cluster_hive'; group = 'cluster_hive'; expected = (& $svcHas 'ClusSvc'); present = $false; files = 0; bytes = [int64]0; reason = ''; source = 'shadow copy' }
    $clf = Join-Path $root 'Windows\Cluster\CLUSDB'
    if (Test-Path -LiteralPath $clf) {
        try { $cl.bytes = (Copy-SsHive $clf (Join-Path $regDir 'CLUSDB.HIVE')); $cl.files = 1; $cl.present = $true } catch { $cl.reason = 'copy failed: ' + $_.Exception.Message }
    } else { $cl.reason = 'not a cluster node' }
    $comps += $cl
    # boot files and BCD from the system volume
    $bf = @{ name = 'boot_files'; group = 'boot_files'; expected = $true; present = $false; files = 0; bytes = [int64]0; reason = ''; source = 'shadow copy' }
    $bdst = Join-Path $stage 'boot'
    foreach ($it in @(@('Boot', 'Boot'), @('bootmgr', 'bootmgr'), @('Windows\Boot', 'Windows-Boot'))) {
        $s = Join-Path $root $it[0]
        if (-not (Test-Path -LiteralPath $s)) { continue }
        try {
            if (Test-Path -LiteralPath $s -PathType Container) { Copy-SsTree $s (Join-Path $bdst $it[1]) } else { New-Item -ItemType Directory -Path $bdst -Force | Out-Null; Copy-Item -LiteralPath $s -Destination (Join-Path $bdst $it[1]) -Force -ErrorAction Stop }
            $bf.present = $true
        } catch { $bf.reason = 'copy failed: ' + $_.Exception.Message }
    }
    if ($bf.present) { $d = Get-DirStat $bdst; $bf.files = $d.files; $bf.bytes = $d.bytes } elseif (-not $bf.reason) { $bf.reason = 'no C:\Boot, C:\bootmgr or C:\Windows\Boot on the system volume' }
    $comps += $bf
    # EFI System Partition: not part of a shadow copy; mounted briefly (read only copy) when it can be assigned a letter
    $esp = @{ name = 'boot_esp'; group = 'boot_esp'; expected = $false; present = $false; files = 0; bytes = [int64]0; reason = ''; source = 'live (the ESP is not shadow-copied)' }
    try {
        $part = Get-Partition -ErrorAction Stop | Where-Object { $_.GptType -eq '{c12a7328-f81f-11d2-ba4b-00a0c93ec93b}' } | Select-Object -First 1
        if (-not $part) { $esp.reason = 'no EFI System Partition (BIOS boot)' }
        else {
            $esp.expected = $true   # UEFI: the ESP is part of a complete state
            $letter = [string]$part.DriveLetter
            if (-not $letter -or $letter -ceq "`0") {
                $used = @(Get-PSDrive -PSProvider FileSystem | ForEach-Object { $_.Name })
                $free = @('S', 'T', 'U', 'V', 'W', 'X', 'Y', 'Z') | Where-Object { $used -cnotcontains $_ } | Select-Object -First 1
                if (-not $free) { throw 'no free drive letter to mount the EFI System Partition' }
                Add-PartitionAccessPath -DiskNumber $part.DiskNumber -PartitionNumber $part.PartitionNumber -AccessPath ($free + ':\') -ErrorAction Stop
                $script:SsEspLetter = $free; $letter = $free
                $script:SsEspPart = @($part.DiskNumber, $part.PartitionNumber)
            }
            Copy-SsTree ($letter + ':\') (Join-Path $stage 'boot\ESP')
            $d = Get-DirStat (Join-Path $stage 'boot\ESP'); $esp.present = $true; $esp.files = $d.files; $esp.bytes = $d.bytes
        }
    } catch { $esp.reason = 'not captured: ' + $_.Exception.Message }
    $comps += $esp
    if ($script:SsEspLetter -and $script:SsEspPart) {
        try { Remove-PartitionAccessPath -DiskNumber $script:SsEspPart[0] -PartitionNumber $script:SsEspPart[1] -AccessPath ($script:SsEspLetter + ':\') -ErrorAction SilentlyContinue } catch { }
        $script:SsEspLetter = ''
    }

    $missing = @(Get-SsMissing $comps)
    $os = (Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction SilentlyContinue)
    $man = [ordered]@{
        format = 'rmm-systemstate-files/1'
        hostname = [string]$env:COMPUTERNAME
        os_build = $(if ($os) { [string]$os.Version + ' (' + [string]$os.Caption + ')' } else { '' })
        captured_at = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
        method = 'file copy from a shadow copy of the system volume; no wbadmin, no ntdsutil, nothing installed'
        wbadmin_available = [bool](Get-Command 'wbadmin.exe' -ErrorAction SilentlyContinue)
        domain_controller = $isDc
        vss_writers = @($script:VssWriters)
        components = @($comps | ForEach-Object { [ordered]@{ name = $_.name; present = [bool]$_.present; expected = [bool]$_.expected; files = [int64]$_.files; bytes = [int64]$_.bytes; source = [string]$_.source; reason = [string]$_.reason; note = [string]$_.note; db_state = [string]$_.db_state } })
        missing_for_complete_state = @($missing)
    }
    [IO.File]::WriteAllText((Join-Path $stage 'manifest.json'), ($man | ConvertTo-Json -Depth 6), (New-Object Text.UTF8Encoding($false)))
    return $man
}

# The state step: shadow copy -> staging -> manifest -> Send-Folder (tag systemstate). Failures go to StepErrors.
function Invoke-SystemState([string[]]$srcDrives) {
    Set-Phase 'system-state pass'
    $hook = 'wbadmin:systemstate'   # hook key kept for the API / report (it now names the system-state step)
    Set-HookResult $hook 'failed'
    $script:StateFatal = $false
    try {
        if (Test-VssWriters) { $script:Consistency = 'inconsistent'; Log 'a VSS writer is in a failed state: this backup is marked inconsistent' }
        # staging: a volume other than the backup sources when there is one, else the system volume; 2 GiB free at least
        $sys = ([string]$env:SystemDrive).ToUpper()
        $st = Find-Staging 2147483648 (@($srcDrives) + @($sys)) $false
        if (-not $st) { $st = Find-Staging 2147483648 @() $false }
        if (-not $st) { throw 'no local volume has 2 GiB free for the system state staging copy' }
        $script:SsDir = Join-Path ($st.Drive + '\') 'RMMBackupStaging\systemstate'
        Remove-Item -LiteralPath $script:SsDir -Recurse -Force -ErrorAction SilentlyContinue
        New-Item -ItemType Directory -Path $script:SsDir -Force | Out-Null
        Protect-Dir $script:SsDir @()   # holds SAM / SECURITY
        $root = New-SsShadow
        $man = Export-SystemState $script:SsDir $root
        Remove-SsShadow
        foreach ($c in @($man.components)) {
            $line = '{0}: {1}, {2} file(s), {3} bytes{4}' -f $c.name, $(if ($c.present) { 'captured' } else { 'not captured' }), $c.files, $c.bytes, $(if ($c.reason) { ' - ' + $c.reason } else { '' })
            Log "system state component $line"
        }
        if ($man.missing_for_complete_state.Count -gt 0) {
            $m = 'system state is incomplete, missing: ' + ($man.missing_for_complete_state -join ', ') + ' (recorded in manifest.json)'
            Log $m; Add-Warn $m; $script:StateNote = $m
        }
        if ($script:StateFatal) { throw 'registry export failed - the system state is useless without the hives (see log)' }
        if (Send-Folder $script:SsDir 'systemstate') { Set-HookResult $hook 'ok' }
        else { $script:StepErrors += 'restic upload of the system state failed - see log'; Log $script:StepErrors[-1] }
    } catch {
        $script:StepErrors += ('systemstate failed: ' + $_.Exception.Message); Log $script:StepErrors[-1]
    } finally {
        Remove-SsShadow
        Remove-SsStaging
    }
}

# ---- file-based system state restore (no wbadmin on the target, or a file-based snapshot). It restores the folder and
# says what is left to the operator; it never touches the registry, AD, SYSVOL or the boot files of the running system.
function Get-ManualSsSteps($man, [string]$dir) {
    $present = @(@($man.components) | Where-Object { $_.present } | ForEach-Object { [string]$_.name })
    $s = @()
    $s += "Restored folder: $dir (nothing was applied to this running system)."
    if ($present -contains 'registry_hives') { $s += 'registry hives: boot WinRE / offline media, then copy registry\<NAME>.HIVE (+ .LOG1/.LOG2) over %SystemRoot%\System32\config\<NAME> (SYSTEM, SOFTWARE, SAM, SECURITY, DEFAULT). Not from the live system.' }
    if ($present -contains 'registry_user_hives') { $s += 'user hives: registry\users\<profile>.NTUSER.DAT back to C:\Users\<profile>\NTUSER.DAT (offline, profile not loaded).' }
    if ($present -contains 'cluster_hive') { $s += 'cluster hive: registry\CLUSDB.HIVE to C:\Windows\Cluster\CLUSDB (cluster service stopped, offline).' }
    if ($present -contains 'sysvol') { $s += 'SYSVOL: restore sysvol\ to C:\Windows\SYSVOL with robocopy /B /COPY:DATSOU (authoritative or not is the operator''s decision).' }
    if ($present -contains 'boot_files' -or $present -contains 'boot_esp') { $s += 'boot / BCD: restore boot\ (C:\Boot, bootmgr, Windows\Boot; boot\ESP to the EFI System Partition), or rebuild with bcdboot from WinRE.' }
    if ($present -contains 'com_plus_registration') { $s += 'COM+ registration database: registration\ back to C:\Windows\registration (offline).' }
    if ($present -contains 'wmi_repository') { $s += 'WMI repository: wbem-repository\ back to C:\Windows\System32\wbem\Repository (WMI service stopped / offline), or rebuild with winmgmt /salvagerepository.' }
    foreach ($n in @('certlog', 'dhcp', 'dfsr', 'iis_config', 'scheduled_tasks')) { if ($present -contains $n) { $s += "${n}: restore its folder from the restored copy with the owning service stopped." } }
    if ($present -contains 'ntds') { $s += 'ACTIVE DIRECTORY (domain controller): ntds\ holds ntds.dit and its edb logs. The agent cannot restore AD safely online. Restore AD with Microsoft''s documented procedure (DSRM, authoritative / non-authoritative restore) or a supported tool; do not copy ntds.dit over a running DC.' }
    return @($s)
}

# Reports the manual path: warn + the systemstate_manual_restore_required check whose evidence lists the components left over.
function Complete-ManualSsRestore([string]$dir, [string]$snapShort) {
    $mf = Get-ChildItem -LiteralPath $dir -Recurse -Depth 3 -Filter 'manifest.json' -File -Force -ErrorAction SilentlyContinue | Select-Object -First 1
    $man = $null
    if ($mf) { try { $man = Get-Content -LiteralPath $mf.FullName -Raw | ConvertFrom-Json } catch { $man = $null } }
    if ($mf) { $dir = Split-Path -Parent $mf.FullName }
    if (-not $man) { $man = [pscustomobject]@{ components = @() } ; Log 'no readable manifest.json in the snapshot; the operator must inspect the restored folder' }
    $comps = @(@($man.components) | Where-Object { $_.present } | ForEach-Object { [string]$_.name })
    if ($comps.Count -eq 0) { $comps = @('(manifest lists none - inspect the folder)') }
    $steps = @(Get-ManualSsSteps $man $dir)
    Log 'This host has no wbadmin.exe (or the snapshot is file-based): the files were restored, but the system state was NOT applied.'
    foreach ($t in $steps) { Log "  manual: $t" }
    Log ('check systemstate_manual_restore_required: warn - evidence: components left to the operator: ' + ($comps -join ', '))
    Log 'The server was NOT rebooted and nothing was installed.'
    Report-Done 'warn' ("systemstate_manual_restore_required: the system state of snapshot $snapShort was restored as files to $dir, not applied. Components left to the operator: " + ($comps -join ', ') + '. Registry hives must go back under %SystemRoot%\System32\config from WinRE/offline; SYSVOL, BCD/boot, COM+ regdb and the WMI repository are manual; for a domain controller AD must be restored from the NTDS copy with Microsoft''s procedure or a supported tool (not possible safely online).')
}

function Invoke-ManualSsRestore([string]$snap, [string]$srcHost) {
    $so = Invoke-Restic @('snapshots', '--no-lock', '--json', $snap)
    if (-not ((($so -join ' ') -cmatch '"systemstate"'))) { Fail "snapshot $($snap.Substring(0, 8)) is not tagged systemstate; nothing was restored" }
    $st = Invoke-Restic @('stats', $snap, '--mode', 'restore-size', '--json')
    $stm = [regex]::Match(($st -join ' '), '"total_size":\s*([0-9]+)')
    if (-not $stm.Success) { Fail 'cannot determine the size of the snapshot; nothing was restored' }
    $need = [int64]$stm.Groups[1].Value + 268435456
    $stv = Find-Staging $need @() $false
    if (-not $stv) { Fail "no local volume has $need bytes free for the restored system state files; nothing was restored" }
    $dir = Join-Path ($stv.Drive + '\') ('RMMRestore\systemstate-' + $J.run_id)
    if (Test-Path -LiteralPath $dir) { Fail "$dir already exists; nothing was restored" }
    Log "file-based system state restore of snapshot $($snap.Substring(0, 8)) (source host $srcHost) to $dir ($($stv.Free) bytes free, need about $need)"
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    Protect-Dir $dir @()
    $o = Invoke-Restic @('restore', $snap, '--no-lock', '--json', '--verify', '--overwrite', 'never', '--target', $dir)
    $rrc = $script:LastExit
    $o | Where-Object { $_ -cmatch '"message_type":"error"' } | Select-Object -First 20 | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
    $sum = $o | Where-Object { $_ -cmatch '"message_type":"summary"' } | Select-Object -Last 1
    if ($sum) { $sj = $sum | ConvertFrom-Json; $script:ResFiles = [int64]$sj.files_restored; $script:ResBytes = [int64]$sj.bytes_restored }
    if ($rrc -ne 0) { Fail "restic restore of the system state snapshot failed (exit $rrc); nothing was applied" }
    Complete-ManualSsRestore $dir $snap.Substring(0, 8)
}

$mutex = New-Object Threading.Mutex($false, 'Global\RMMBackupRunner')
try {
    # one runner at a time per host: a second job waits (up to 2h) instead of failing.
    # An abandoned mutex (previous runner killed) is ours: WaitOne throws but we hold it.
    $got = $false
    if ($Mode -ceq 'list' -or $Mode -ceq 'media') { $got = $true }   # list and scan only read: they answer while a backup runs
    else { try { $got = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $got = $true } }
    if (-not $got) {
        Invoke-RestMethod -Method Post -Uri "$Api/backup/agent/report/" -Headers $Headers -ContentType 'application/json' `
            -Body '{"phase":"start","message":"waiting for another backup run on this host"}' | Out-Null
        try { $got = $mutex.WaitOne(7200000) } catch [Threading.AbandonedMutexException] { $got = $true }
    }
    if (-not $got) {
        $script:Reported = $true
        $b = '{"phase":"done","status":"error","message":"another backup run held the host lock for over 2h"}'
        Invoke-RestMethod -Method Post -Uri "$Api/backup/agent/report/" -Headers $Headers -ContentType 'application/json' -Body $b | Out-Null
        exit 1
    }

    try { $J = Invoke-RestMethod -Uri "$Api/backup/agent/job/" -Headers $Headers -UseBasicParsing }
    catch { Fail "could not fetch the job from $Api (expired token or API error): $($_.Exception.Message)" }
    Invoke-RestMethod -Method Post -Uri "$Api/backup/agent/report/" -Headers $Headers -ContentType 'application/json' `
        -Body '{"phase":"start","message":"running"}' | Out-Null
    $jobMode = [string]$J.mode; if (-not $jobMode) { $jobMode = 'backup' }
    if ($jobMode -cne $Mode) { Fail "the job document is for mode '$jobMode' but this runner was started in mode '$Mode'" }
    if ($Mode -ceq 'media') {   # the scan: the same enumeration a backup run uses, no repository, no lock
        Log 'scanning for connected removable and network volumes'
        $script:MediaVolumes = @(Get-MediaVolumes)
        Report-Done 'ok' ("scan finished: $(@($script:MediaVolumes).Count) volume(s)")
        exit 0
    }
    Start-CancelPoller
    Start-LiveFlusher
    $D = $J.dest
    Resolve-Settings
    Log "job '$($J.job)' run $($J.run_id) on $($J.host) -> $($D.provider) (mode $Mode)"
    if ($Mode -cne 'backup') { [Console]::OutputEncoding = [Text.Encoding]::UTF8 }   # file names in restic's JSON are UTF-8
    if ($Mode -ceq 'backup') { try { Find-Docker } catch { Log 'docker detection failed' } }

    if (-not [Environment]::Is64BitOperatingSystem) { Fail '32-bit Windows is not supported' }
    $Tools = $J.tools

    # ------------------------------------------------------------ engines (pinned + verified)
    $Restic = Join-Path $Bin "restic-$($Tools.restic_version).exe"
    if (-not (Test-Path $Restic)) {
        Log "installing restic $($Tools.restic_version)"
        $v = $Tools.restic_version
        $zip = Join-Path $Work 'restic.zip'
        Get-Verified "https://github.com/restic/restic/releases/download/v$v/restic_${v}_windows_amd64.zip" $zip $Tools.restic.'windows-amd64'
        Expand-One $zip "restic_${v}_windows_amd64.exe" "$Restic.new"
        Move-Item "$Restic.new" $Restic -Force
        Remove-Item $zip -Force
    }
    $Rclone = Join-Path $Bin "rclone-$($Tools.rclone_version).exe"
    function Need-Rclone {
        if (Test-Path $Rclone) { return }
        Log "installing rclone $($Tools.rclone_version)"
        $v = $Tools.rclone_version
        $zip = Join-Path $Work 'rclone.zip'
        Get-Verified "https://downloads.rclone.org/v$v/rclone-v$v-windows-amd64.zip" $zip $Tools.rclone.'windows-amd64'
        Expand-One $zip "rclone-v$v-windows-amd64/rclone.exe" "$Rclone.new"
        Move-Item "$Rclone.new" $Rclone -Force
        Remove-Item $zip -Force
    }

    # ------------------------------------------------------------ repository
    $env:RESTIC_PASSWORD = $J.repo_password
    $env:RESTIC_CACHE_DIR = Join-Path $Base 'cache'
    $ResticOpts = @()

    function Use-Rclone([string]$type) {
        Need-Rclone
        # empty config: everything comes from RCLONE_CONFIG_RMMB_* (silences "config not found")
        $env:RCLONE_CONFIG = Join-Path $Work 'rclone.conf'
        Set-Content -Path $env:RCLONE_CONFIG -Value '' -Encoding ASCII
        $env:RCLONE_CONFIG_RMMB_TYPE = $type
        $env:RCLONE_CONFIG_RMMB_HOST = $D.host
        if ([int]$D.port -gt 0) { $env:RCLONE_CONFIG_RMMB_PORT = [string]$D.port }
        $user = [string]$D.username
        if ($type -eq 'smb' -and $user.Contains('\')) {
            $env:RCLONE_CONFIG_RMMB_DOMAIN = $user.Split('\')[0]; $user = $user.Split('\', 2)[1]
        }
        if ($user) { $env:RCLONE_CONFIG_RMMB_USER = $user }
        if ($D.secret) {
            $env:RCLONE_CONFIG_RMMB_PASS = ($D.secret | & $Rclone obscure -)
            if ($LASTEXITCODE -ne 0) { Fail 'rclone obscure failed' }
        }
        if ($type -eq 'ftp' -and $D.tls) { $env:RCLONE_CONFIG_RMMB_EXPLICIT_TLS = 'true' }
        $script:ResticOpts += @('-o', "rclone.program=$Rclone")
    }

    switch ($D.provider) {
        's3' {
            $ep = if ($D.endpoint) { $D.endpoint.TrimEnd('/') } else { "https://s3.$(if ($D.region) { $D.region } else { 'us-east-1' }).amazonaws.com" }
            $env:AWS_ACCESS_KEY_ID = $D.username
            $env:AWS_SECRET_ACCESS_KEY = $D.secret
            $env:AWS_DEFAULT_REGION = if ($D.region) { $D.region } else { 'us-east-1' }
            $env:RESTIC_REPOSITORY = "s3:$ep/" + (Join-RepoPath @($D.share, $D.path, $J.repo_path))
        }
        { $_ -in @('smb', 'ftp', 'sftp') } {
            Use-Rclone $D.provider
            $env:RESTIC_REPOSITORY = 'rclone:rmmb:' + (Join-RepoPath @($D.share, $D.path, $J.repo_path))
        }
        'local' {
            $env:RESTIC_REPOSITORY = (Join-Path $D.path ($J.repo_path -replace '/', '\'))
            if ($Mode -ceq 'backup') { New-Item -ItemType Directory -Path $env:RESTIC_REPOSITORY -Force | Out-Null }
        }
        'nfs' { Fail 'NFS locations are Linux-only; use an SMB location for Windows hosts' }
        default { Fail "unknown destination type '$($D.provider)'" }
    }
    $J.repo_password = $null; $D.secret = $null
    Log ('repository: ' + ($env:RESTIC_REPOSITORY -replace '@.*', ''))

    function Invoke-Restic([string[]]$a) { return Invoke-Tool $Restic ($ResticOpts + $a) }

    Set-Phase 'opening the repository'
    Invoke-Restic @('cat', 'config') | Out-Null
    if ($script:LastExit -ne 0) {
        # list and restore only read: a missing repository is an error, never a reason to create one
        if ($Mode -cne 'backup') { Fail 'no repository found for this host on this location (nothing was created)' }
        Log 'no repository yet - initialising'
        Set-Phase 'repo init'
        Invoke-Restic @('init') | Out-Null
        if ($script:LastExit -ne 0) {
            # behind restic, rclone only says "exit status 1"; ask rclone directly for the real cause
            # (e.g. 'failed to make FTP connection ... 530'). Lines naming pass/obscure never leave the host.
            $why = $null
            if ($env:RCLONE_CONFIG_RMMB_TYPE) {
                # stderr to a file, 'Continue': PS 5.1 would throw on native stderr under 'Stop'
                $probeFile = Join-Path $Work 'probe.txt'
                & {
                    $ErrorActionPreference = 'Continue'
                    & $Rclone lsd 'rmmb:' --retries 1 --low-level-retries 1 --contimeout 20s --timeout 30s 2> $probeFile | Out-Null
                }
                $why = Get-Content $probeFile -ErrorAction SilentlyContinue |
                    Where-Object { $_ -cmatch 'ERROR|CRITICAL|Failed|failed' -and $_ -notmatch 'pass(word)? *[=:]|obscure' } |
                    Select-Object -Last 1
                Remove-Item $probeFile -Force -ErrorAction SilentlyContinue
                if ($why) { Log "rclone probe: $why" }
            }
            if (-not $why) {
                $why = Get-Content $LogFile -ErrorAction SilentlyContinue | Where-Object { $_ -match 'Fatal|error' } | Select-Object -Last 1
            }
            if ($why) { $why = ($why -creplace '^.*(CRITICAL|ERROR) *: *', '') -replace '(Fatal: )+', 'Fatal: ' }
            if ($why -and $why.Length -gt 300) { $why = $why.Substring(0, 300) }
            $hint = ''
            if ($D.provider -eq 'ftp' -and $D.tls -and "$why" -match '530') { $hint = ' (FTPS is on: the server may not support explicit TLS)' }
            if (-not $why) { $why = 'see log' }
            Fail "could not open or create the repository$($hint): $why"
        }
    }
    if ($Mode -ceq 'backup') { Invoke-Restic @('unlock') | Out-Null }

    # ------------------------------------------------------------ list (browse) and restore
    function Test-SnapId([string]$id) { return ($id -cmatch '^[0-9a-f]{64}$') }
    function Test-ResticPath([string]$p) {
        return (($p -cmatch '^/') -and ($p -cnotmatch '[\x00-\x1f\x7f]') -and (($p -split '/') -cnotcontains '..'))
    }
    function Test-WinTarget([string]$t) {
        if ($t -cnotmatch '^[A-Za-z]:\\') { return $false }
        if ($t -cmatch '["<>|?*%&^!]' -or $t.Substring(2).Contains(':')) { return $false }
        if ((($t -split '[\\/]+')) -contains '..') { return $false }
        return $true
    }

    if ($Mode -ceq 'list') {
        $script:ListOp = [string]$J.op
        if ($script:ListOp -ceq 'snapshots') {
            Log 'listing snapshots (read-only)'
            $o = Invoke-Restic @('snapshots', '--no-lock', '--json')
            if ($script:LastExit -ne 0) { Fail "restic snapshots failed (exit $($script:LastExit)) - see log" }
            $script:ListSnaps = (@($o) -join '')
            if ($script:ListSnaps.Length -gt 8000000) { Fail 'too many snapshots to list in one answer' }
            # snapshots without a summary (old restic): restore-size via `restic stats`, newest 20 only, once;
            # a failure leaves that size unknown
            try {
                $noSum = @(($script:ListSnaps | ConvertFrom-Json) | Where-Object { -not $_.summary -and $_.id -cmatch '^[0-9a-f]{64}$' } |
                    Sort-Object { [string]$_.time } -Descending | Select-Object -First 20)
                $parts = @()
                foreach ($ns in $noSum) {
                    $so = Invoke-Restic @('stats', '--no-lock', [string]$ns.id, '--mode', 'restore-size', '--json')
                    if ($script:LastExit -eq 0 -and ((@($so) -join '') -match '"total_size":(\d+)')) { $parts += ('"' + $ns.id + '":' + $Matches[1]) }
                }
                $script:ListSizes = ($parts -join ',')
            } catch { Log "size lookup skipped: $($_.Exception.Message)" }
        } elseif ($script:ListOp -ceq 'ls') {
            if (-not (Test-SnapId ([string]$J.snapshot_id))) { Fail 'snapshot id must be 64 hex characters' }
            $dir = [string]$J.path; if (-not $dir) { $dir = '/' }
            if (-not (Test-ResticPath $dir)) { Fail 'bad path' }
            Log ("listing $dir of snapshot " + ([string]$J.snapshot_id).Substring(0, 8) + ' (one level, read-only)')
            $o = Invoke-Restic @('ls', '--no-lock', '--json', [string]$J.snapshot_id, $dir)
            if ($script:LastExit -ne 0) { Fail "restic ls failed (exit $($script:LastExit)) - see log" }
            $nodes = @($o | Where-Object { $_ -cmatch '"struct_type":"node"' })
            if ($nodes.Count -gt $ListMax) { $script:ListTrunc = $true; $nodes = @($nodes | Select-Object -First $ListMax); Log "listing cut at $ListMax entries" }
            $script:ListNodes = $nodes
        } else { Fail "unknown list operation '$($script:ListOp)'" }
        Report-Done 'ok' 'listed'
        exit 0
    }

    if ($Mode -ceq 'restore') {
        $snap = [string]$J.snapshot_id
        if (-not (Test-SnapId $snap)) { Fail 'snapshot id must be 64 hex characters' }
        $kind = [string]$J.kind
        $full = ($kind -ceq 'server')
        $rpaths = @($J.paths | Where-Object { $_ })

        if ($kind -ceq 'systemstate') {
            # ---- System state recovery (OS level, disruptive). The API already required the typed host name and the
            # acknowledgement. Steps: hostname check, restic restore of the tagged snapshot into a LOCAL staging folder,
            # wbadmin start systemstaterecovery from it. The machine is NOT rebooted by this runner.
            $srcHost = [string]$J.source_host
            $here = [string]$env:COMPUTERNAME
            if (-not $srcHost -or $srcHost -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$') { Fail 'the job document carries no valid source host name; nothing was restored' }
            if ($srcHost.ToLower() -cne $here.ToLower()) {
                Fail "machine name mismatch: the system state is from '$srcHost' but this machine is '$here'. A system state can only be recovered onto a machine with the same name; nothing was restored"
            }
            $wb = Get-Command 'wbadmin.exe' -ErrorAction SilentlyContinue
            if (-not $wb) {
                # no wbadmin and nothing is installed: restore the snapshot as files and leave the OS-level steps to the operator
                Invoke-ManualSsRestore $snap $srcHost
                exit 0
            }
            $so = Invoke-Restic @('snapshots', '--no-lock', '--json', $snap)
            if (-not ((($so -join ' ') -cmatch '"systemstate"'))) { Fail "snapshot $($snap.Substring(0, 8)) is not tagged systemstate; nothing was restored" }
            $st = Invoke-Restic @('stats', $snap, '--mode', 'restore-size', '--json')
            $stm = [regex]::Match(($st -join ' '), '"total_size":\s*([0-9]+)')
            if (-not $stm.Success) { Fail 'cannot determine the size of the snapshot; nothing was restored' }
            $ssBytes = [int64]$stm.Groups[1].Value
            $need = $ssBytes + [int64]($ssBytes / 5) + 268435456
            $stv = Find-Staging $need @() $true
            if (-not $stv) { Fail "no local volume has $need bytes free (and no existing WindowsImageBackup folder) for the staging copy of the system state; nothing was restored" }
            $vol = $stv.Drive.ToUpper()
            $stage = Join-Path ($vol + '\') ('RMMRestore\ss-' + $J.run_id)
            if (Test-Path -LiteralPath $stage) { Fail "staging folder $stage already exists; nothing was restored" }
            $wsbRoot = $vol + '\WindowsImageBackup'
            $ssRc = $null
            try {
                Log "system state recovery of snapshot $($snap.Substring(0, 8)) (source host $srcHost): staging on $vol ($($stv.Free) bytes free, need about $need)"
                New-Item -ItemType Directory -Path $stage -Force | Out-Null
                $o = Invoke-Restic (@('restore', $snap, '--no-lock', '--json', '--verify', '--overwrite', 'never', '--target', $stage))
                $rrc = $script:LastExit
                $o | Where-Object { $_ -cmatch '"message_type":"error"' } | Select-Object -First 20 | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
                $sum = $o | Where-Object { $_ -cmatch '"message_type":"summary"' } | Select-Object -Last 1
                if ($sum) { $sj = $sum | ConvertFrom-Json; $script:ResFiles = [int64]$sj.files_restored; $script:ResBytes = [int64]$sj.bytes_restored }
                if ($rrc -ne 0) { Fail "restic restore of the system state snapshot failed (exit $rrc); nothing was applied" }
                $wsb = @(Get-ChildItem -LiteralPath $stage -Directory -Recurse -Depth 3 -Filter 'WindowsImageBackup' -Force -ErrorAction SilentlyContinue | Select-Object -First 1)
                if ($wsb.Count -eq 0) {
                    # a file-based snapshot (manifest.json): wbadmin cannot read it. Keep the restored files for the operator.
                    $mfs = @(Get-ChildItem -LiteralPath $stage -Recurse -Depth 3 -Filter 'manifest.json' -File -Force -ErrorAction SilentlyContinue | Select-Object -First 1)
                    if ($mfs.Count -eq 0) { Fail 'the snapshot holds no WindowsImageBackup folder and no manifest.json; nothing was applied' }
                    $keep = Join-Path ($vol + '\') ('RMMRestore\systemstate-' + $J.run_id)
                    Move-Item -LiteralPath $stage -Destination $keep
                    $script:KeepSs = $keep
                    Log 'the snapshot is a file-based system state (no wbadmin format): wbadmin recovery is not possible for it'
                    throw 'RMMSS-MANUAL'
                }
                # wbadmin reads a backup from the ROOT of a volume (or a share): move the restored folder there (same volume, instant)
                if (Test-Path -LiteralPath $wsbRoot) { Fail "$wsbRoot already exists; nothing was applied" }
                Move-Item -LiteralPath $wsb[0].FullName -Destination $wsbRoot
                $vo = Invoke-Tool $wb.Source @('get', 'versions', ('-backupTarget:' + $vol), ('-machine:' + $srcHost))
                @($vo) | Select-Object -Last 40 | ForEach-Object { Log "  wbadmin: $_" }
                # newest version that can recover system state (blocks are listed oldest first)
                $ver = ''
                $cur = ''
                foreach ($l in @($vo)) {
                    if ($l -cmatch '^\s*Version identifier:\s*(\S+)') { $cur = $Matches[1]; continue }
                    if ($cur -and $l -cmatch 'Can [Rr]ecover:.*System ?[Ss]tate') { $ver = $cur }
                }
                if (-not $ver) { Fail "wbadmin finds no system state version for machine $srcHost in the restored backup; nothing was applied" }
                $wa = @('start', 'systemstaterecovery', ('-version:' + $ver), ('-backupTarget:' + $vol), '-quiet', ('-machine:' + $srcHost))
                if ($J.authoritative_sysvol -eq $true) { $wa += '-authsysvol'; Log 'authoritative SYSVOL restore requested (-authsysvol)' }
                Log ('wbadmin ' + ($wa -join ' '))
                Test-Cancelled
                $wo = Invoke-Tool $wb.Source $wa
                $ssRc = [int]$script:LastExit
                @($wo) | Select-Object -Last 40 | ForEach-Object { Log "  wbadmin: $_" }
            } catch {
                if ($_.Exception.Message -cne 'RMMSS-MANUAL') { throw }
            } finally {
                Remove-Item -LiteralPath $wsbRoot -Recurse -Force -ErrorAction SilentlyContinue
                Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
            }
            if ($script:KeepSs) { Complete-ManualSsRestore $script:KeepSs $snap.Substring(0, 8); exit 0 }
            if ($null -eq $ssRc) { Fail 'wbadmin did not run; nothing was applied' }
            if ($ssRc -eq 0) {
                Log "check systemstate_applied: pass - evidence: wbadmin exit code $ssRc"
                Log 'The server was NOT rebooted by this restore. Reboot it (planned) to finish applying the registry / AD / SYSVOL state.'
                Report-Done 'ok' "systemstate_applied: pass (wbadmin exit code $ssRc). Snapshot $($snap.Substring(0, 8)) recovered; the server was NOT rebooted - a reboot is required to finish."
                exit 0
            }
            Log "check systemstate_applied: FAIL - evidence: wbadmin exit code $ssRc"
            Report-Done 'error' "systemstate_applied: FAIL (wbadmin exit code $ssRc); the system state was not applied - see log. The server was not rebooted."
            exit 1
        }

        if (-not $full -and $rpaths.Count -eq 0) { Fail 'no paths to restore' }
        foreach ($rp in $rpaths) {
            if (-not (Test-ResticPath ([string]$rp))) { Fail 'refusing a path that is not absolute or has control characters or ..' }
            if ([string]$rp -ceq '/') { Fail "refusing to restore '/' as a whole" }
        }
        if ($kind -ceq 'files' -or $full) {
            $inc = @()
            foreach ($rp in $rpaths) { $inc += @('--include', [string]$rp) }
            $fullTotal = [int64]0
            if ($full) {
                # Whole-server restore: every path of the FILE snapshot, minus this machine's own identity and runtime
                # files, ALWAYS (the document's list is merged in, never trusted alone): restoring another server's
                # TacticalAgent / Mesh folders would make this machine act as that server in the RMM.
                $never = @('/C/Program Files/TacticalAgent', '/C/ProgramData/TacticalRMM', '/C/Program Files/Mesh Agent',
                    '/C/Program Files (x86)/Mesh Agent', '/C/ProgramData/RMMBackup', '/C/RMMRestore', '/C/RMMBackupStaging')
                $so = Invoke-Restic @('snapshots', '--json', $snap)
                if ((($so -join ' ') -cmatch '"image"') -or (($so -join ' ') -cmatch '"image-meta"')) { Fail "snapshot $($snap.Substring(0, 8)) is a disk image snapshot, not a file snapshot; a whole-server file restore needs the file snapshot of the run" }
                $ex = @($never) + @($J.excludes | Where-Object { $_ })
                foreach ($e in $ex) { $inc += @('--exclude', [string]$e) }
                $st = Invoke-Restic @('stats', $snap, '--mode', 'restore-size', '--json')
                $stm = [regex]::Match(($st -join ' '), '"total_size":\s*([0-9]+)')
                if (-not $stm.Success) { Fail 'cannot determine the size of the snapshot; nothing was restored' }
                $fullTotal = [int64]$stm.Groups[1].Value
                Log "whole-server restore: all paths of the snapshot ($fullTotal bytes); excluded: $($never -join ', ')"
            }
            $inPlace = ($J.overwrite -eq $true)
            $stagingRoot = Join-Path $env:SystemDrive ('RMMRestore\.staging-' + $J.run_id)
            if ($inPlace) {
                foreach ($rp in $rpaths) { if ([string]$rp -cnotmatch '^/[A-Za-z](/|$)') { Fail "cannot restore $rp over its original location (not a drive path)" } }
                if (Test-Path -LiteralPath $stagingRoot) { Fail "staging folder $stagingRoot already exists" }
                $target = $stagingRoot
                Log 'restoring over the ORIGINAL locations (overwrite confirmed by the operator); nothing is deleted'
            } else {
                $target = [string]$J.target_path
                if (-not (Test-WinTarget $target) -or $target.Length -le 3) { Fail 'target must be a drive path to a folder, e.g. D:\Restore' }
                if (Test-Path -LiteralPath $target) {
                    $it = Get-Item -LiteralPath $target -Force
                    if (-not $it.PSIsContainer -or @(Get-ChildItem -LiteralPath $target -Force -ErrorAction SilentlyContinue).Count -gt 0) {
                        Fail "target $target exists and is not an empty folder - nothing was restored"
                    }
                }
                Log "restoring into $target (new folder); snapshot paths /C/... appear as $target\C\..."
            }
            if ($full) {
                $drv = (Split-Path -Qualifier $target).TrimEnd(':')
                $free = [int64](Get-PSDrive -Name $drv -ErrorAction Stop).Free
                $needb = $fullTotal + [int64]($fullTotal / 20) + 268435456
                if ($free -lt $needb) { Fail "not enough free space on ${drv}: $free bytes free, $needb needed ($fullTotal bytes in the snapshot); nothing was restored" }
                Log "free space on ${drv}: $free bytes, needed $needb"
            }
            New-Item -ItemType Directory -Path $target -Force | Out-Null
            $rargs = @('restore', $snap, '--no-lock', '--json', '--verify', '--overwrite', 'never') + $inc + @('--target', $target)
            $o = Invoke-Restic $rargs
            $rrc = $script:LastExit
            $o | Where-Object { $_ -cmatch '"message_type":"error"' } | Select-Object -First 20 | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
            $sum = $o | Where-Object { $_ -cmatch '"message_type":"summary"' } | Select-Object -Last 1
            if ($sum) { $sj = $sum | ConvertFrom-Json; $script:ResFiles = [int64]$sj.files_restored; $script:ResBytes = [int64]$sj.bytes_restored }
            if ($rrc -ne 0) { Fail "restic restore failed (exit $rrc) - see log; files already written stay in $target" }
            if ($inPlace -and $full) {
                foreach ($dd in @(Get-ChildItem -LiteralPath $stagingRoot -Directory -Force -ErrorAction SilentlyContinue | Where-Object { $_.Name -cmatch '^[A-Za-z]$' })) {
                    $dstRoot = $dd.Name.ToUpper() + ':\'
                    if (-not (Test-Path -LiteralPath $dstRoot)) { Log "drive $dstRoot does not exist here; skipped"; continue }
                    Copy-Item -Path (Join-Path $dd.FullName '*') -Destination $dstRoot -Recurse -Force
                    Log "copied drive $($dd.Name) to $dstRoot"
                }
                Remove-Item -LiteralPath $stagingRoot -Recurse -Force -ErrorAction SilentlyContinue
                $where = 'the original locations'
            }
            elseif ($inPlace) {
                foreach ($rp in $rpaths) {
                    $m = [regex]::Match([string]$rp, '^/([A-Za-z])(/.*)?$')
                    $dst = $m.Groups[1].Value.ToUpper() + ':' + ($m.Groups[2].Value -replace '/', '\')
                    if ($dst.Length -le 2) { $dst = $dst + '\' }
                    $src = Join-Path $stagingRoot ($m.Groups[1].Value + ($m.Groups[2].Value -replace '/', '\'))
                    if (-not (Test-Path -LiteralPath $src)) { Log "not in the restored data: $rp"; continue }
                    if ((Get-Item -LiteralPath $src -Force).PSIsContainer) {
                        New-Item -ItemType Directory -Path $dst -Force | Out-Null
                        Copy-Item -Path (Join-Path $src '*') -Destination $dst -Recurse -Force
                    } else {
                        New-Item -ItemType Directory -Path (Split-Path -Parent $dst) -Force | Out-Null
                        Copy-Item -LiteralPath $src -Destination $dst -Force
                    }
                    Log "copied $rp to $dst"
                }
                Remove-Item -LiteralPath $stagingRoot -Recurse -Force -ErrorAction SilentlyContinue
                $where = 'the original locations'
            } else { $where = $target }
            if ($script:ResFiles -eq 0) { Report-Done 'warn' 'restore finished but no files were restored (nothing matched in the snapshot?)'; exit 0 }
            Report-Done 'ok' "restored $($script:ResFiles) file(s), $($script:ResBytes) bytes to $where, verified"
            exit 0
        }
        elseif ($kind -ceq 'image') {
            $img = [string]$rpaths[0]
            $target = [string]$J.target_path
            if (-not (Test-WinTarget $target) -or $target.Length -le 3) { Fail 'image target must be a drive path to a new file' }
            if (Test-Path -LiteralPath $target) { Fail "image target $target already exists - choose a new file name; nothing was written" }
            New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
            Log "restoring image $img of snapshot $($snap.Substring(0, 8)) to the file $target (no wbadmin restore)"
            # restic dump writes the bytes to stdout: copy them to the file as bytes (PowerShell's > would re-encode them)
            $psi = New-Object Diagnostics.ProcessStartInfo
            $psi.FileName = $Restic
            $dumpArgs = @($ResticOpts + @('dump', '--no-lock', $snap, $img))
            $psi.Arguments = (($dumpArgs | ForEach-Object { '"' + ([string]$_ -replace '"', '\"') + '"' }) -join ' ')
            $psi.UseShellExecute = $false
            $psi.RedirectStandardOutput = $true
            $psi.RedirectStandardError = $true
            $proc = [Diagnostics.Process]::Start($psi)
            $errTask = $proc.StandardError.ReadToEndAsync()
            $fs = [IO.File]::Open($target, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
            try { $proc.StandardOutput.BaseStream.CopyTo($fs) } finally { $fs.Dispose() }
            $proc.WaitForExit()
            $err = $errTask.Result
            if ($err) { Add-Content -Path $LogFile -Value (($err -split "`n" | Select-Object -Last 50) -join "`n") -Encoding UTF8 }
            if ($proc.ExitCode -ne 0) {
                Remove-Item -LiteralPath $target -Force -ErrorAction SilentlyContinue
                Fail "restic dump failed (exit $($proc.ExitCode)) - the partial file was removed"
            }
            Test-Cancelled
            $script:ResFiles = 1; $script:ResBytes = (Get-Item -LiteralPath $target).Length
            $sha = (Get-FileHash -Algorithm SHA256 -LiteralPath $target).Hash.ToLower()
            $so = Invoke-Restic @('snapshots', '--no-lock', '--json', $snap)
            $want = ''
            $wm = [regex]::Match((@($so) -join ''), 'sha256:([0-9a-f]{64})')
            if ($wm.Success) { $want = $wm.Groups[1].Value }
            if (-not $want) {
                Report-Done 'warn' "image written to $target ($($script:ResBytes) bytes, sha256 $sha); the snapshot records no sha256 to check it against (restic itself verified every block it read)"
            } elseif ($want -ceq $sha) {
                Report-Done 'ok' "image written to $target ($($script:ResBytes) bytes), sha256 $sha matches the one recorded in the snapshot"
            } else {
                Report-Done 'error' "image written to $target but its sha256 $sha differs from the recorded $want"
                exit 1
            }
            exit 0
        }
        else { Fail "unknown restore kind '$kind'" }
    }

    # ------------------------------------------------------------ backup
    # additive: the file pass and the system-state snapshot are independent. The state step also runs for an image.
    $DoImage = ($BackupType -cin @('image', 'both'))
    $DoState = ($IncludeState -or $DoImage)
    # no paths and not all drives, with system state on: a system-state-only job (what an old type-systemstate job became)
    $DoFiles = ($AllDrives -or @($J.paths | Where-Object { $_ }).Count -gt 0 -or -not $IncludeState)
    $sysDrive = ([string]$env:SystemDrive).ToUpper()
    $vols = @(Get-LocalVolumes)
    $script:VolumesSeen = @($vols | ForEach-Object { @{ path = ($_.Drive + '\'); fstype = [string]$_.Fs; size = [int64]$_.Size } })
    Log "backup type: $BackupType, system state: $DoState, all drives: $AllDrives, volumes seen: $(@($vols).Count)"

    # never backed up: this runner's folders, Windows\Temp, the repository (when it is a local folder)
    $script:NeverDirs = @($Work, $Bin, (Join-Path $Base 'cache'), (Join-Path ([string]$env:SystemRoot) 'Temp'))
    $excludeDrives = @()
    if ($D.provider -ceq 'local' -and ([string]$env:RESTIC_REPOSITORY) -cmatch '^[A-Za-z]:') {
        $script:NeverDirs += [string]$env:RESTIC_REPOSITORY
        $excludeDrives += ([string]$env:RESTIC_REPOSITORY).Substring(0, 2).ToUpper()
    }
    $paths = @(); $missing = @(); $srcDrives = @()
    $status = 'ok'; $msg = ''
    # optional removable / network media (off by default): the same enumeration as the scan, run NOW
    $MediaMode = (Get-Setting 'include_media' 'none').ToLower()
    $MediaPlan = @{ Incl = @(); Fixed = @(); Missing = @(); Notes = @() }
    $mediaFailed = ''
    if ($MediaMode -cin @('all', 'selected')) {
        Log "removable and network media: $MediaMode"
        Set-Phase 'media enumeration'
        $entries = @()
        if ($MediaMode -ceq 'selected') {
            try { $entries = @((Get-Setting 'media_paths' '[]') | ConvertFrom-Json) } catch { $mediaFailed = 'cannot read the media selection (RMM_BACKUP_MEDIA_PATHS is not valid JSON)'; Log "media: $mediaFailed" }
        }
        if (-not $mediaFailed) {
            $repoRoot = ''; if ($D.provider -ceq 'local') { $repoRoot = [string]$env:RESTIC_REPOSITORY }
            $MediaPlan = Select-Media $MediaMode $entries @(Get-MediaVolumes) $repoRoot
            foreach ($n in @($MediaPlan.Notes)) { Log $n }
            foreach ($mp in @($MediaPlan.Missing)) { Add-Skip $mp 'removable or network medium not connected' }
            $mediaBytes = [int64]0
            foreach ($mv in @($MediaPlan.Incl)) {
                $used = [int64]0; if ($null -ne $mv.size -and $null -ne $mv.free) { $used = [Math]::Max([int64]0, [int64]$mv.size - [int64]$mv.free) } elseif ($null -ne $mv.size) { $used = [int64]$mv.size }
                $mediaBytes += $used
                Log ('media: ' + $mv.kind + ' ' + $mv.path + $(if ($mv.label) { ' [' + $mv.label + ']' } else { '' }) + ' (' + $mv.fs + ', size ' + (Format-Bytes $mv.size) + ', used ' + (Format-Bytes $used) + ')')
            }
            Log ('media to read: ' + (Format-Bytes $mediaBytes) + ' in ' + @($MediaPlan.Incl).Count + ' volume(s)')
        }
    } elseif ($MediaMode -cne 'none') { Log "RMM_BACKUP_INCLUDE_MEDIA '$MediaMode' is not none, all or selected: media stay excluded"; $MediaMode = 'none' }
    if ($DoFiles) {
        if ($AllDrives -or @($J.paths | Where-Object { $_ }).Count -eq 0) {
            # one volume at a time, never the staging or repository volume
            $needStage = ($DoState -or ($ConsMode -ceq 'app' -and @($SqlHooks).Count -gt 0))
            if ($needStage) {
                $stg = Find-Staging 0 (@($sysDrive) + $excludeDrives) $true
                if ($stg) { $excludeDrives += $stg.Drive.ToUpper(); Log "all drives: $($stg.Drive) is kept for staging (system state / SQL dumps) and is not backed up as a source" }
            }
            foreach ($v in $vols) {
                if ($excludeDrives -contains $v.Drive.ToUpper()) { Log "all drives: skipping $($v.Drive) (staging or repository volume)"; Add-Skip ($v.Drive + '\') 'excluded: staging or repository volume'; continue }
                $paths += ($v.Drive + '\')
            }
            Log ('all drives: ' + ($paths -join ', '))
            foreach ($nd in @($script:NeverDirs)) { if ($nd) { Add-Skip ([string]$nd) 'excluded: backup runner files, repository or Windows temp' } }
            foreach ($nf in @('pagefile.sys', 'hiberfil.sys', 'swapfile.sys', 'System Volume Information')) { Add-Skip $nf 'excluded: paging, hibernation or system metadata' }
            if ($paths.Count -eq 0) { Fail 'all drives: no local fixed volume with a drive letter is left to back up' }
        } else {
            $optional = @('C:\Users', 'C:\ProgramData', 'C:\inetpub', 'C:\Shares', 'C:\srv')   # the default set: absent on a host is normal
            foreach ($p in @($J.paths)) {
                if (-not $p) { continue }
                if (-not (Test-Path -LiteralPath $p) -and ($optional -contains ([string]$p).TrimEnd('\'))) {
                    Log "default path $p does not exist on this host: skipped"; Add-Skip $p 'default path does not exist on this host'; continue
                }
                if (Test-NeverPath $p) { Log "skipping ${p}: runner folders, the repository, Windows\Temp and paging/hibernation files are never backed up"; Add-Skip $p 'excluded: runner, repository, temp or paging path'; continue }
                if (Test-Path -LiteralPath $p) { $paths += $p } else { $missing += $p; Add-Skip $p 'path does not exist' }
            }
            if ($paths.Count -eq 0) { Fail ("none of the job's paths exist on this host (or all are excluded system paths): " + (@($J.paths) -join ', ')) }
            if ($missing.Count -gt 0) { Log ('skipping paths that do not exist: ' + ($missing -join ', ')) }
        }
        foreach ($fp in @($MediaPlan.Fixed)) {   # selected FIXED volumes stay in the ordinary (VSS) pass
            if (Test-NeverPath $fp) { Log "media: fixed volume $fp is a runner / repository / temp path: skipped"; Add-Skip $fp 'excluded: runner, repository, temp or paging path' }
            elseif (Test-Path -LiteralPath $fp) { if ($paths -notcontains $fp) { $paths += $fp; Log "media: fixed volume $fp joins the ordinary backup" } }
            else { Log "media: fixed volume $fp is not present: skipped"; Add-Skip $fp 'path does not exist' }
        }
        $srcDrives = Get-SourceDrives $paths
        Log ('effective paths (' + $paths.Count + '): ' + ($paths -join ' | '))

        # optional: Docker configs (never docker runtime data)
        $incDocker = ([string]$env:RMM_BACKUP_INCLUDE_DOCKER).Trim()
        if (-not $incDocker) { $incDocker = Get-Setting 'include_docker' '0' }
        if (Test-On $incDocker) {
            if ($script:DockerDetected) {
                Log 'including Docker configs in this backup'
                try {
                    Export-Docker
                    foreach ($dp in (@('C:\docker', (Join-Path $env:ProgramData 'Docker\config')) + @($script:DockerProjects))) {
                        if ($dp -and (Test-Path -LiteralPath $dp) -and ($paths -notcontains $dp)) { $paths += $dp }
                    }
                    $paths += $script:DockerExport
                } catch { Log 'docker export failed; Docker configs skipped'; Remove-DockerExport }
            } else { Log 'Docker configs requested but Docker was not detected on this host; skipped' }
        }

        # consistency: the file snapshot is always a VSS shadow copy (crash consistent at least)
        Log "consistency mode: $ConsMode"
        Set-Phase 'VSS writer check'
        if ($ConsMode -cne 'none') {
            $script:Consistency = 'crash'
            if (Test-VssWriters) {
                # still back up: the shadow copy is taken anyway, but the result is flagged
                $script:Consistency = 'inconsistent'
                $script:VssWarned = $true
                Log 'a VSS writer is in a failed state: this backup is marked inconsistent'
            }
        }
        if ($ConsMode -ceq 'app') {
            Set-Phase 'SQL hooks'
            foreach ($h in $SqlHooks) { Invoke-SqlHook $h $srcDrives }
            if ($script:SqlStageDir -and (@(Get-ChildItem -LiteralPath $script:SqlStageDir -Filter '*.bak' -File -ErrorAction SilentlyContinue).Count -gt 0)) {
                $paths += (Split-Path -Parent $script:SqlStageDir)
                Log "SQL dumps in $script:SqlStageDir are part of this backup"
            }
            if ($script:Consistency -ceq 'crash' -and -not ($script:HookResults.Values -contains 'failed')) { $script:Consistency = 'app' }
        }
        $pathsFile = Join-Path $Work 'paths.txt'; $exclFile = Join-Path $Work 'excludes.txt'
        [IO.File]::WriteAllLines($pathsFile, [string[]]$paths)
        $never = @($script:NeverDirs) + @('pagefile.sys', 'hiberfil.sys', 'swapfile.sys', 'System Volume Information')
        [IO.File]::WriteAllLines($exclFile, [string[]](@($never) + @($J.excludes | Where-Object { $_ })))

        $parentId = ([string](Get-Setting 'parent' '')).ToLower()
        if (-not (Test-SnapId $parentId)) { $parentId = '' }
        $bargs = @('backup', '--json', '--use-fs-snapshot', '--host', $J.host, '--tag', 'rmm-backup', '--tag', "run-$($J.run_id)") + @(Get-JobTag)
        if ($parentId) { $bargs += @('--parent', $parentId) }
        $bargs += @('--files-from', $pathsFile, '--exclude-file', $exclFile)
        if ([int]$J.limit_upload_kib -gt 0) { $bargs += @('--limit-upload', [string]$J.limit_upload_kib) }
        Log 'backup starting (VSS)'
        Set-Target (Get-JobRoot $paths) $false
        Set-Phase 'file pass (VSS shadow copy)'
        $out = Invoke-Restic $bargs
        $rc = $script:LastExit
        $summary = $out | Where-Object { $_ -match '"message_type":"summary"' } | Select-Object -Last 1
        $out | Where-Object { $_ -match '"message_type":"error"' } | Select-Object -First 20 | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
        if ($summary) {
            $s = $summary | ConvertFrom-Json
            # data_added_packed = actual repository growth (after compression)
            $script:Stats.bytes_added = if ($null -ne $s.data_added_packed) { $s.data_added_packed } else { $s.data_added }
            $script:Stats.total_bytes = $s.total_bytes_processed
            $script:Stats.files_new = $s.files_new
            if ($s.snapshot_id) { $script:Stats.snapshot_id = [string]$s.snapshot_id; $script:FilesSnap = [string]$s.snapshot_id }
            if ($null -ne $s.files_changed) { $script:Sum.files_changed = [int64]$s.files_changed }
            if ($null -ne $s.files_unmodified) { $script:Sum.files_unmodified = [int64]$s.files_unmodified }
            if ($null -ne $s.total_files_processed) { $script:Sum.total_files = [int64]$s.total_files_processed }
        }
        # restic error items -> skipped paths
        foreach ($el in @($out | Where-Object { $_ -match '"message_type":"error"' } | Select-Object -First 200)) {
            try {
                $eo = $el | ConvertFrom-Json
                if ($eo.item) {
                    $why = 'could not be read'
                    if ($eo.error.message) { $why = [string]$eo.error.message } elseif ($eo.error.Op) { $why = [string]$eo.error.Op + ' failed' }
                    Add-Skip ([string]$eo.item) $why
                }
            } catch { }
        }
        $msg = 'snapshot ' + ([string]$script:Stats.snapshot_id).Substring(0, [Math]::Min(8, ([string]$script:Stats.snapshot_id).Length))
        if ($rc -eq 3) { $status = 'warn'; $msg += ', but some files could not be read (see log)'; Add-Warn 'some files could not be read (restic exit 3)' }
        elseif ($rc -ne 0) { Fail "restic backup failed (exit $rc) - see log" }
        if ($missing.Count -gt 0) { $status = 'warn'; $msg += '; missing paths: ' + ($missing -join ', '); Add-Warn ('missing paths: ' + ($missing -join ', ')) }

        # file / byte count of every effective path in the snapshot (best effort; never fails the run)
        $cntSnap = [string]$script:Stats.snapshot_id
        if (Test-SnapId $cntSnap) {
            foreach ($cp in $paths) {
                try {
                    $rp = '/' + ([string]$cp).Substring(0, 1) + $(if (([string]$cp).Length -gt 2) { ([string]$cp).Substring(2).Replace('\', '/').TrimEnd('/') } else { '' })
                    $nf = [int64]0; $nb = [int64]0
                    foreach ($ln in @(Invoke-Restic @('ls', '--no-lock', '--json', $cntSnap, $rp))) {
                        if ($ln -cmatch '"type":"file"') { $nf++; if ($ln -cmatch '"size":(\d+)') { $nb += [int64]$Matches[1] } }
                    }
                    Log "path $cp : $nf file(s), $nb bytes in the snapshot"
                } catch { Log "path ${cp}: count unavailable: $($_.Exception.Message)" }
            }
        }

        # delta against ONE parent: new/changed/unmodified from restic's summary, deleted from restic diff
        $newSnap = [string]$script:Stats.snapshot_id
        if ($parentId -and (Test-SnapId $newSnap)) {
            $script:Sum.diff_parent = $parentId
            Log ('diff against parent ' + $parentId.Substring(0, 8))
            $diffOk = $false
            try {
                $dOut = Join-Path $Work 'diff.out'; $dErr = Join-Path $Work 'diff.err'
                $dargs = @($ResticOpts + @('diff', '--json', $parentId, $newSnap)) | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }
                $dp = Start-Process -FilePath $Restic -ArgumentList $dargs -NoNewWindow -PassThru -RedirectStandardOutput $dOut -RedirectStandardError $dErr
                if ($dp.WaitForExit(900000)) {
                    $dp.WaitForExit()
                    $st = Select-String -Path $dOut -Pattern '"message_type":"statistics"' -SimpleMatch -ErrorAction SilentlyContinue | Select-Object -Last 1
                    if ($dp.ExitCode -eq 0 -and $st) {
                        $so = $st.Line | ConvertFrom-Json
                        if ($null -ne $so.removed.files -and $null -ne $so.removed.bytes) {
                            $script:Sum.files_deleted = [int64]$so.removed.files
                            $script:Sum.bytes_removed = [int64]$so.removed.bytes
                            if ($null -ne $so.added.bytes) { $script:Sum.bytes_new_files = [int64]$so.added.bytes }
                            $diffOk = $true
                        }
                    }
                } else {
                    try { $dp.Kill() } catch { }
                    Log 'restic diff timed out after 15 minutes'
                }
            } catch { Log ('restic diff error: ' + $_.Exception.Message) }
            Remove-Item $dOut, $dErr -Force -ErrorAction SilentlyContinue
            if (-not $diffOk) {
                $script:Sum.files_deleted = $null; $script:Sum.bytes_removed = $null; $script:Sum.bytes_new_files = $null
                Add-Warn ('restic diff against parent ' + $parentId.Substring(0, 8) + ' failed: deleted files unknown')
            }
        } elseif (Test-SnapId $newSnap) {
            # first backup of this job on this host: everything is new, nothing was deleted
            $script:Sum.files_deleted = 0; $script:Sum.bytes_removed = 0
            if ($summary) { $script:Sum.bytes_new_files = [int64]$s.total_bytes_processed }
        }
        # the dumps are in the repository now
        Remove-SqlStaging
        Remove-DockerExport
        $failedHooks = @($script:HookResults.Keys | Where-Object { $script:HookResults[$_] -ceq 'failed' })
        if ($failedHooks.Count -gt 0) { if ($status -ceq 'ok') { $status = 'warn' }; $msg += '; hooks failed: ' + ($failedHooks -join ', '); Add-Warn ('hooks failed: ' + ($failedHooks -join ', ')) }
        if ($script:Consistency -ceq 'inconsistent') { if ($status -ceq 'ok') { $status = 'warn' }; $msg += '; VSS writer in failed state'; Add-Warn 'a VSS writer was in a failed state: backup marked inconsistent' }
    }

    # ------------------------------------------------------------ media pass (a second restic run, NO --use-fs-snapshot)
    # Removable FAT/exFAT sticks and network shares cannot be VSS-snapshotted, so they are never in the pass above. This is a
    # plain live backup of the media roots into the same repository, tagged `media`; its own size / added are logged. A failure
    # here is reported as `warn` (the main snapshot, if any, stands), never silently ok and never error.
    if ($mediaFailed) {
        $mo = Get-MediaOutcome $status $msg 99 $mediaFailed; $status = $mo.status; $msg = $mo.msg; Add-Warn $mo.warn
    } elseif (@($MediaPlan.Incl).Count -gt 0) {
        $mRoots = @($MediaPlan.Incl | ForEach-Object { [string]$_.path })
        $mrc = 0; $mDetail = ''
        try {
            $mPaths = Join-Path $Work 'media-paths.txt'; $mExcl = Join-Path $Work 'media-excludes.txt'
            [IO.File]::WriteAllLines($mPaths, [string[]]$mRoots)
            [IO.File]::WriteAllLines($mExcl, [string[]](Get-MediaExcludes $mRoots @($script:NeverDirs) @($J.excludes | Where-Object { $_ })))
            $margs = @('backup', '--json', '--host', $J.host, '--tag', 'rmm-backup', '--tag', "run-$($J.run_id)") + @(Get-JobTag) + @('--tag', 'media')
            if ([int]$J.limit_upload_kib -gt 0) { $margs += @('--limit-upload', [string]$J.limit_upload_kib) }
            $margs += @('--files-from', $mPaths, '--exclude-file', $mExcl)
            Log ('media backup starting (live, no VSS): ' + ($mRoots -join ' | '))
            Set-Phase 'media pass'
            $mout = Invoke-Restic $margs
            $mrc = [int]$script:LastExit
            $mout | Where-Object { $_ -match '"message_type":"error"' } | Select-Object -First 20 | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
            $msum = $mout | Where-Object { $_ -match '"message_type":"summary"' } | Select-Object -Last 1
            if ($msum -and ($mrc -eq 0 -or $mrc -eq 3)) {
                $ms = $msum | ConvertFrom-Json
                $mAdded = if ($null -ne $ms.data_added_packed) { $ms.data_added_packed } else { $ms.data_added }
                $mSnap = [string]$ms.snapshot_id
                Log ('media backup: snapshot ' + $mSnap.Substring(0, [Math]::Min(8, $mSnap.Length)) + ', read ' + (Format-Bytes $ms.total_bytes_processed) + ', added ' + (Format-Bytes $mAdded) + ' to the repository')
                $msg += '; media snapshot ' + $mSnap.Substring(0, [Math]::Min(8, $mSnap.Length)) + ' (' + $mRoots.Count + ' volume(s), read ' + (Format-Bytes $ms.total_bytes_processed) + ', added ' + (Format-Bytes $mAdded) + ')'
            } elseif ($mrc -eq 0) { $mrc = 1; $mDetail = 'restic reported no summary' }
        } catch { $mrc = 1; $mDetail = $_.Exception.Message }
        Remove-Item -LiteralPath (Join-Path $Work 'media-paths.txt'), (Join-Path $Work 'media-excludes.txt') -Force -ErrorAction SilentlyContinue
        $mo = Get-MediaOutcome $status $msg $mrc $mDetail; $status = $mo.status; $msg = $mo.msg
        if ($mo.warn) { Add-Warn $mo.warn; Log $mo.warn }
    }

    # ------------------------------------------------------------ system state + bare-metal image
    # the system-state snapshot is its own restic snapshot (wbadmin into the staging folder, then restic of that folder),
    # the same run id and tags as the file snapshot. Its errors are kept apart: they make the run `warn`, never `ok`, and
    # never hide a file snapshot that was taken.
    if ($DoState) {
        Invoke-SystemState $srcDrives
        if ($script:VssFailed -and -not $script:VssWarned) { $script:VssWarned = $true; if ($status -ceq 'ok') { $status = 'warn' }; $msg += '; VSS writer in failed state'; Add-Warn 'a VSS writer was in a failed state: backup marked inconsistent' }
        $stateErrors = @($script:StepErrors)
        $script:StepErrors = @()
        if ($stateErrors.Count -gt 0) {
            $script:StateFailed = $true
            Set-HookResult 'wbadmin:systemstate' 'failed'
            $m = 'system state failed: ' + ($stateErrors -join '; ')
            Add-Warn $m
            if ($status -ceq 'ok') { $status = 'warn' }
            if ($script:StateFatal) { $status = 'error' }   # the registry export is the one component that must not fail
            $msg += '; ' + $m
            if ($DoFiles -and $script:FilesSnap) { $msg += ' (file snapshot ' + $script:FilesSnap.Substring(0, 8) + ' was taken)' }
        } elseif ($script:Stats.systemstate_snapshot_id) {
            $msg += '; system state snapshot ' + ([string]$script:Stats.systemstate_snapshot_id).Substring(0, 8)
            if ($script:StateNote) { $msg += ' (' + $script:StateNote + ')' }
            if (-not $DoFiles) { $msg = $msg.TrimStart('; ') }
        }
    }
    if ($DoImage) { Invoke-Wbadmin 'image' $srcDrives }
    if ($script:StepErrors.Count -gt 0) { $status = 'error'; $msg += '; ' + ($script:StepErrors -join '; ') }
    if ($script:StateFailed -and -not $DoFiles -and $status -ceq 'warn' -and -not $script:Stats.snapshot_id) { $status = 'error' }   # nothing at all was backed up

    # ------------------------------------------------------------ retention + validation
    $forget = @('forget', '--host', $J.host, '--tag', 'rmm-backup', '--keep-daily', [string]$J.keep_daily, '--keep-weekly', [string]$J.keep_weekly,
        '--keep-monthly', [string]$J.keep_monthly)
    if ($J.prune) { $forget += '--prune' }
    Set-Phase $(if ($J.prune) { 'forget / prune' } else { 'forget (retention)' })
    Log ('retention: ' + ($forget -join ' '))
    Invoke-Restic $forget | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
    if ($script:LastExit -ne 0) { $status = 'warn'; $msg += '; retention failed'; Add-Warn 'retention (forget) failed' }
    # extract snapshots (files copied out of an image for a restore) are not matched by the forget above (tag rmm-backup only);
    # one that was not forgotten after its restore is removed here after 2 days
    Invoke-Restic @('forget', '--host', 'rmm-extract', '--tag', 'rmm-extract', '--keep-within', '2d') | ForEach-Object { Add-Content -Path $LogFile -Value $_ }

    $check = @('check')
    if ($J.check_subset) { $check += "--read-data-subset=$($J.check_subset)" }
    Set-Phase 'check'
    Log ('validation: ' + ($check -join ' '))
    Invoke-Restic $check | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
    if ($script:LastExit -ne 0) {
        $status = 'error'; $msg += '; REPOSITORY CHECK FAILED - do not trust this repo until investigated'
    } else {
        $msg += '; check ok'
        if ($J.check_subset) { $msg += " (read $($J.check_subset) of data)" }
    }

    Set-Phase 'report'
    $snaps = Invoke-Restic @('snapshots', '--host', $J.host, '--json')
    try { $script:Stats.snapshots = @(($snaps -join '') | ConvertFrom-Json).Count } catch { }

    Report-Done $status $msg
    if ($status -eq 'error') { exit 1 }
    exit 0
}
catch {
    if (-not $script:Reported) { Report-Done 'error' ("runner error: " + $_.Exception.Message) }
    exit 1
}
finally {
    foreach ($v in @('RESTIC_PASSWORD', 'AWS_SECRET_ACCESS_KEY', 'RCLONE_CONFIG_RMMB_PASS')) {
        Remove-Item "Env:$v" -ErrorAction SilentlyContinue
    }
    Stop-BgJob $script:PollJob; $script:PollJob = $null
    try { Remove-SqlStaging } catch { }
    try { Remove-DockerExport } catch { }
    try { Remove-WsbDir } catch { }
    try { Remove-SsShadow } catch { }
    try { Remove-SsStaging } catch { }
    try { $mutex.ReleaseMutex() } catch { }
    Stop-BgJob $script:LiveJob; $script:LiveJob = $null
    Remove-Item $LiveOffFile -Force -ErrorAction SilentlyContinue
    Remove-Item $LogFile -Force -ErrorAction SilentlyContinue
    Remove-Item $CancelFlag -Force -ErrorAction SilentlyContinue
}

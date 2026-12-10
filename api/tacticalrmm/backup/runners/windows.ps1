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
#                           image, both  the file pass + wbadmin system state + bare-metal image (as before)
#   RMM_BACKUP_INCLUDE_SYSTEMSTATE  1 = also take the wbadmin system state as its OWN snapshot (additive: files, image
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
if ($Mode -cnotmatch '^(backup|list|restore)$') { Write-Output 'RMM_BACKUP_MODE must be backup, list or restore'; exit 2 }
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

# JSON for one string value (PS 5.1 ConvertTo-Json on a bare string gives a quoted JSON string)
function Json-Str([string]$v) { return (ConvertTo-Json -InputObject ([string]$v) -Compress) }

function Report-Read([string]$status, [string]$message) {
    $tail = (Get-Content -Path $LogFile -Tail 300 -ErrorAction SilentlyContinue) -join "`n"
    $b = New-Object Text.StringBuilder
    [void]$b.Append('{"phase":"done","status":' + (Json-Str $status) + ',"message":' + (Json-Str $message) + ',')
    if ($Mode -ceq 'list') {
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
# /backup/agent/log/ as {token, offset, chunk}: offset = bytes already sent, chunk <= 64 KB cut at a
# line end. The same scriptblock runs in a background job (loop) and inline (final flush). Best
# effort: every failure is swallowed and retried on the next tick; it never fails the run.
$script:LiveJob = $null
$LiveOffFile = Join-Path $Work "run-$PID.off"
$script:LiveSb = {
    param([string]$api, [string]$tok, [string]$logfile, [string]$offfile, [bool]$loop)
    $h = @{ 'X-Backup-Token' = $tok }
    do {
        if ($loop) { Start-Sleep -Seconds 10 }
        try {
            $off = [int64]0
            if (Test-Path $offfile) { $t = (Get-Content -Path $offfile -Raw -ErrorAction SilentlyContinue); if ($t -match '^\s*(\d+)') { $off = [int64]$Matches[1] } }
            $fs = [IO.File]::Open($logfile, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
            try {
                if ($off -eq 0 -and $fs.Length -ge 3) {   # skip the UTF-8 byte order mark
                    $bom = New-Object byte[] 3; [void]$fs.Read($bom, 0, 3)
                    if ($bom[0] -eq 0xEF -and $bom[1] -eq 0xBB -and $bom[2] -eq 0xBF) { $off = 3 }
                }
                if ($fs.Length - $off -gt 4194304) { $off = $fs.Length - 4194304 }   # the server keeps 4 MB at most
                $loops = 0
                while ($loops -lt 64) {
                    $loops++
                    $len = $fs.Length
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
                    Invoke-RestMethod -Method Post -Uri "$api/backup/agent/log/" -Headers $h -TimeoutSec 20 `
                        -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body)) | Out-Null
                    $off += $cut
                    Set-Content -Path $offfile -Value ([string]$off) -ErrorAction SilentlyContinue
                }
            } finally { $fs.Dispose() }
        } catch { }
    } while ($loop)
}
function Start-LiveFlusher {
    if ($Mode -ceq 'list') { return }   # a browse listing has no log to stream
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
    if ($Mode -cne 'list') { try { & $script:LiveSb $Api $Token $LogFile $LiveOffFile $false } catch { } }
}

function Report-Done([string]$status, [string]$message) {
    if (Test-Path $CancelFlag) { $status = 'cancelled'; $message = 'cancelled by the operator (restic stopped, staging cleaned up)' }
    Log "result: $status - $message"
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

# Every 15 s ask the API whether the operator stopped this run; if so write the flag file and keep
# stopping restic until the runner has unwound. Runs as a background job, stopped in 'finally'.
function Start-CancelPoller {
    $sb = {
        param([string]$api, [string]$tok, [string]$flag)
        $h = @{ 'X-Backup-Token' = $tok }
        $stop = $false
        while ($true) {
            if ($stop) { Start-Sleep -Seconds 2 } else { Start-Sleep -Seconds 15 }
            if (-not $stop) {
                try {
                    $r = Invoke-RestMethod -Uri "$api/backup/agent/cancel/" -Headers $h -UseBasicParsing
                    if ($r.cancel -eq $true) { Set-Content -Path $flag -Value 'cancel'; $stop = $true }
                } catch { }
            }
            if ($stop) { Get-Process -Name 'restic-*' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue }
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
    $out = & $exe @arguments 2> $errFile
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

# vssadmin list writers: log every writer state, return $true when a writer is in a failed state.
function Test-VssWriters {
    $failed = $false
    try {
        $lines = Invoke-Merged 'vssadmin.exe' @('list', 'writers')
        $name = ''; $seen = 0; $sql = ''
        $lastErr = @{}
        foreach ($l in $lines) {
            if ($l -cmatch "^\s*Writer name: '(.*)'") { $name = $Matches[1]; continue }
            if ($l -cmatch '^\s*Last error: (.*)$' -and $name) { $lastErr[$name] = $Matches[1].Trim(); continue }
            if ($l -cmatch '^\s*State: \[(\d+)\] (.*)$' -and $name) {
                $seen++
                $num = [int]$Matches[1]; $txt = $Matches[2].Trim()
                if ($name -ceq 'SqlServerWriter') { $sql = $txt }
                if ($num -eq 8 -or $txt -cmatch 'Failed') {
                    $failed = $true
                    Log "VSS writer FAILED: $name - $txt (last error: $($lastErr[$name]))"
                } else { Log "VSS writer: $name - $txt" }
            }
        }
        if ($seen -eq 0) { Log ('vssadmin list writers: no writer state could be read: ' + (($lines | Select-Object -First 3) -join ' | ')) }
        elseif ($SqlHooks.Count -gt 0 -and -not $sql) { Log 'VSS: SqlServerWriter is not listed although SQL Server hooks are configured' }
        elseif ($sql -and $sql -cnotmatch '^Stable') { Log "VSS: SqlServerWriter is not Stable ($sql)" }
    } catch { Log "vssadmin list writers failed: $($_.Exception.Message)" }
    return $failed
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
    Log "uploading $dir through restic (tag $kind)"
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
    return ($rc -eq 0 -or $rc -eq 3)
}

# wbadmin step: kind is 'systemstate' or 'image'. Never installs anything; records failures in StepErrors.
function Invoke-Wbadmin([string]$kind, [string[]]$srcDrives) {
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

$mutex = New-Object Threading.Mutex($false, 'Global\RMMBackupRunner')
try {
    # one runner at a time per host: a second job waits (up to 2h) instead of failing.
    # An abandoned mutex (previous runner killed) is ours: WaitOne throws but we hold it.
    $got = $false
    if ($Mode -ceq 'list') { $got = $true }   # list only reads: it answers while a backup runs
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

    Invoke-Restic @('cat', 'config') | Out-Null
    if ($script:LastExit -ne 0) {
        # list and restore only read: a missing repository is an error, never a reason to create one
        if ($Mode -cne 'backup') { Fail 'no repository found for this host on this location (nothing was created)' }
        Log 'no repository yet - initialising'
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
            if (-not $wb) { Fail 'wbadmin.exe not found - the Windows Server Backup feature is not installed on this host (nothing was installed); nothing was restored' }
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
                if ($wsb.Count -eq 0) { Fail 'the snapshot holds no WindowsImageBackup folder; nothing was applied' }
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
            } finally {
                Remove-Item -LiteralPath $wsbRoot -Recurse -Force -ErrorAction SilentlyContinue
                Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
            }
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
            foreach ($p in @($J.paths)) {
                if (-not $p) { continue }
                if (Test-NeverPath $p) { Log "skipping ${p}: runner folders, the repository, Windows\Temp and paging/hibernation files are never backed up"; Add-Skip $p 'excluded: runner, repository, temp or paging path'; continue }
                if (Test-Path -LiteralPath $p) { $paths += $p } else { $missing += $p; Add-Skip $p 'path does not exist' }
            }
            if ($paths.Count -eq 0) { Fail ("none of the job's paths exist on this host (or all are excluded system paths): " + (@($J.paths) -join ', ')) }
            if ($missing.Count -gt 0) { Log ('skipping paths that do not exist: ' + ($missing -join ', ')) }
        }
        $srcDrives = Get-SourceDrives $paths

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
        if ($ConsMode -cne 'none') {
            $script:Consistency = 'crash'
            if (Test-VssWriters) {
                # still back up: the shadow copy is taken anyway, but the result is flagged
                $script:Consistency = 'inconsistent'
                Log 'a VSS writer is in a failed state: this backup is marked inconsistent'
            }
        }
        if ($ConsMode -ceq 'app') {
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

    # ------------------------------------------------------------ system state + bare-metal image
    # the system-state snapshot is its own restic snapshot (wbadmin into the staging folder, then restic of that folder),
    # the same run id and tags as the file snapshot. Its errors are kept apart: they make the run `warn`, never `ok`, and
    # never hide a file snapshot that was taken.
    if ($DoState) {
        Invoke-Wbadmin 'systemstate' $srcDrives
        $stateErrors = @($script:StepErrors)
        $script:StepErrors = @()
        if ($stateErrors.Count -gt 0) {
            $script:StateFailed = $true
            Set-HookResult 'wbadmin:systemstate' 'failed'
            $m = 'system state failed: ' + ($stateErrors -join '; ')
            Add-Warn $m
            if ($status -ceq 'ok') { $status = 'warn' }
            $msg += '; ' + $m
            if ($DoFiles -and $script:FilesSnap) { $msg += ' (file snapshot ' + $script:FilesSnap.Substring(0, 8) + ' was taken)' }
        } elseif ($script:Stats.systemstate_snapshot_id) {
            $msg += '; system state snapshot ' + ([string]$script:Stats.systemstate_snapshot_id).Substring(0, 8)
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
    Log ('retention: ' + ($forget -join ' '))
    Invoke-Restic $forget | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
    if ($script:LastExit -ne 0) { $status = 'warn'; $msg += '; retention failed'; Add-Warn 'retention (forget) failed' }
    # extract snapshots (files copied out of an image for a restore) are not matched by the forget above (tag rmm-backup only);
    # one that was not forgotten after its restore is removed here after 2 days
    Invoke-Restic @('forget', '--host', 'rmm-extract', '--tag', 'rmm-extract', '--keep-within', '2d') | ForEach-Object { Add-Content -Path $LogFile -Value $_ }

    $check = @('check')
    if ($J.check_subset) { $check += "--read-data-subset=$($J.check_subset)" }
    Log ('validation: ' + ($check -join ' '))
    Invoke-Restic $check | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
    if ($script:LastExit -ne 0) {
        $status = 'error'; $msg += '; REPOSITORY CHECK FAILED - do not trust this repo until investigated'
    } else {
        $msg += '; check ok'
        if ($J.check_subset) { $msg += " (read $($J.check_subset) of data)" }
    }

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
    try { $mutex.ReleaseMutex() } catch { }
    Stop-BgJob $script:LiveJob; $script:LiveJob = $null
    Remove-Item $LiveOffFile -Force -ErrorAction SilentlyContinue
    Remove-Item $LogFile -Force -ErrorAction SilentlyContinue
    Remove-Item $CancelFlag -Force -ErrorAction SilentlyContinue
}

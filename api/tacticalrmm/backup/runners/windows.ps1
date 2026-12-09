# RMM backup runner - Windows (PowerShell 5.1+, runs as SYSTEM). Dispatched by the RMM backup
# module; edit it in the source tree (backup/runners/windows.ps1), not in the Script Manager.
#
# Input (env, set by the dispatcher): RMM_BACKUP_API, RMM_BACKUP_TOKEN (one run, expires).
# Paths, destination and the repository password are fetched with that token, so nothing secret
# is in the script body, its arguments, or the TRMM audit log.
# Destinations: S3 (native), SMB / FTP / SFTP (through rclone, no drive mapping), local path.
# NFS is Linux-only. Open files are read from a VSS shadow copy (restic --use-fs-snapshot).
#
# Optional env (set by the dispatcher; the same contract as the Linux runner):
#   RMM_BACKUP_CONSISTENCY  none | crash | app   (default none = plain VSS file backup)
#   RMM_BACKUP_IMAGE_MODE   off | image | both   (default off; image and both add wbadmin
#                           system state + bare-metal image uploaded through restic. The file
#                           backup always runs too.)
#   RMM_BACKUP_DB_HOOKS     JSON list; type sqlserver entries: {type, database, optional instance}
#   RMM_BACKUP_FREEZE_MAX, RMM_BACKUP_COW_PERCENT  Linux only, read and ignored here
# The report adds consistency_achieved, snapshot_backend, freeze_ms and hook_results.

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Api = $env:RMM_BACKUP_API
$Token = $env:RMM_BACKUP_TOKEN
if (-not $Api -or -not $Token) { Write-Output 'RMM_BACKUP_API / RMM_BACKUP_TOKEN not set'; exit 2 }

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
$script:Stats = @{ bytes_added = 0; total_bytes = 0; files_new = 0; snapshots = 0; snapshot_id = '' }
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
$script:DockerExport = Join-Path $Work 'docker-export'
# Go-template format strings, built so the script text holds no double braces (the RMM script engine reads those)
$script:FmtNames = '{' + '.Names}'
$script:FmtImages = '{' + '.Repository}:' + '{' + '.Tag}'

function Log([string]$msg) {
    $line = '{0} {1}' -f (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'), $msg
    Write-Output $line
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

function Report-Done([string]$status, [string]$message) {
    if (Test-Path $CancelFlag) { $status = 'cancelled'; $message = 'cancelled by the operator (restic stopped, staging cleaned up)' }
    Log "result: $status - $message"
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
        duration_seconds = [int]((Get-Date) - $T0).TotalSeconds
        consistency_achieved = $script:Consistency
        snapshot_backend = $script:SnapBackend
        freeze_ms        = [int]$script:FreezeMs
        hook_results     = $script:HookResults
        docker_detected  = [bool]$script:DockerDetected
        docker_projects  = @($script:DockerProjects)
        docker_containers = [int]$script:DockerContainers
        log              = $tail
    } | ConvertTo-Json -Compress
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
    $script:PollJob = Start-Job -ScriptBlock $sb -ArgumentList $Api, $Token, $CancelFlag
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
$ConsMode = ([string]$env:RMM_BACKUP_CONSISTENCY).Trim().ToLower()
if ($ConsMode -cnotin @('none', 'crash', 'app')) { $ConsMode = 'none' }
$ImgMode = ([string]$env:RMM_BACKUP_IMAGE_MODE).Trim().ToLower()
if ($ImgMode -cnotin @('off', 'image', 'both')) { $ImgMode = 'off' }
$SqlHooks = @()
if ($env:RMM_BACKUP_DB_HOOKS) {
    try {
        $SqlHooks = @(@($env:RMM_BACKUP_DB_HOOKS | ConvertFrom-Json) | Where-Object { $_ -and $_.type -ceq 'sqlserver' })
    } catch { $SqlHooks = @(); Log "RMM_BACKUP_DB_HOOKS is not valid JSON, ignored: $($_.Exception.Message)" }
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
    foreach ($d in @(Get-CimInstance -ClassName Win32_LogicalDisk | Where-Object { $_.DriveType -eq 3 })) {
        [pscustomobject]@{ Drive = [string]$d.DeviceID; Free = [int64]$d.FreeSpace; Size = [int64]$d.Size }
    }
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
function Send-Folder([string]$dir, [string]$kind) {
    $a = @('backup', '--json', '--host', $J.host, '--tag', 'rmm-backup', '--tag', "run-$($J.run_id)", '--tag', $kind)
    if ([int]$J.limit_upload_kib -gt 0) { $a += @('--limit-upload', [string]$J.limit_upload_kib) }
    $a += $dir
    Log "uploading $dir through restic (tag $kind)"
    $o = R $a
    $rc = $script:LastExit
    $o | Where-Object { $_ -match '"message_type":"error"' } | Select-Object -First 10 | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
    $sm = $o | Where-Object { $_ -match '"message_type":"summary"' } | Select-Object -Last 1
    if ($sm) {
        $x = $sm | ConvertFrom-Json
        $add = $x.data_added; if ($null -ne $x.data_added_packed) { $add = $x.data_added_packed }
        $script:Stats.bytes_added = [int64]$script:Stats.bytes_added + [int64]$add
        $script:Stats.total_bytes = [int64]$script:Stats.total_bytes + [int64]$x.total_bytes_processed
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
    try { $got = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $got = $true }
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
    Start-CancelPoller
    $D = $J.dest
    Log "job '$($J.job)' run $($J.run_id) on $($J.host) -> $($D.provider)"
    try { Find-Docker } catch { Log 'docker detection failed' }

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
            New-Item -ItemType Directory -Path $env:RESTIC_REPOSITORY -Force | Out-Null
        }
        'nfs' { Fail 'NFS locations are Linux-only; use an SMB location for Windows hosts' }
        default { Fail "unknown destination type '$($D.provider)'" }
    }
    $J.repo_password = $null; $D.secret = $null
    Log ('repository: ' + ($env:RESTIC_REPOSITORY -replace '@.*', ''))

    function R([string[]]$a) { return Invoke-Tool $Restic ($ResticOpts + $a) }

    R @('cat', 'config') | Out-Null
    if ($script:LastExit -ne 0) {
        Log 'no repository yet - initialising'
        R @('init') | Out-Null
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
    R @('unlock') | Out-Null

    # ------------------------------------------------------------ backup
    $paths = @(); $missing = @()
    foreach ($p in @($J.paths)) {
        if (-not $p) { continue }
        if (Test-Path -LiteralPath $p) { $paths += $p } else { $missing += $p }
    }
    if ($paths.Count -eq 0) { Fail ("none of the job's paths exist on this host: " + (@($J.paths) -join ', ')) }
    if ($missing.Count -gt 0) { Log ('skipping paths that do not exist: ' + ($missing -join ', ')) }
    $srcDrives = Get-SourceDrives $paths

    # optional: Docker configs (never docker runtime data)
    $incDocker = ([string]$env:RMM_BACKUP_INCLUDE_DOCKER).Trim()
    if (-not $incDocker) { $incDocker = [string]$J.rmm_backup_include_docker }
    if ($incDocker -in @('1', 'True', 'true')) {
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
    Log "consistency mode: $ConsMode, image mode: $ImgMode"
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
    [IO.File]::WriteAllLines($exclFile, [string[]]@($J.excludes | Where-Object { $_ }))

    $bargs = @('backup', '--json', '--use-fs-snapshot', '--host', $J.host, '--tag', 'rmm-backup', '--tag', "run-$($J.run_id)",
        '--files-from', $pathsFile, '--exclude-file', $exclFile)
    if ([int]$J.limit_upload_kib -gt 0) { $bargs += @('--limit-upload', [string]$J.limit_upload_kib) }
    Log 'backup starting (VSS)'
    $out = R $bargs
    $rc = $script:LastExit
    $summary = $out | Where-Object { $_ -match '"message_type":"summary"' } | Select-Object -Last 1
    $out | Where-Object { $_ -match '"message_type":"error"' } | Select-Object -First 20 | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
    if ($summary) {
        $s = $summary | ConvertFrom-Json
        # data_added_packed = actual repository growth (after compression)
        $script:Stats.bytes_added = if ($null -ne $s.data_added_packed) { $s.data_added_packed } else { $s.data_added }
        $script:Stats.total_bytes = $s.total_bytes_processed
        $script:Stats.files_new = $s.files_new
        if ($s.snapshot_id) { $script:Stats.snapshot_id = $s.snapshot_id.Substring(0, 8) }
    }
    $status = 'ok'; $msg = "snapshot $($script:Stats.snapshot_id)"
    if ($rc -eq 3) { $status = 'warn'; $msg += ', but some files could not be read (see log)' }
    elseif ($rc -ne 0) { Fail "restic backup failed (exit $rc) - see log" }
    if ($missing.Count -gt 0) { $status = 'warn'; $msg += '; missing paths: ' + ($missing -join ', ') }
    # the dumps are in the repository now
    Remove-SqlStaging
    Remove-DockerExport
    $failedHooks = @($script:HookResults.Keys | Where-Object { $script:HookResults[$_] -ceq 'failed' })
    if ($failedHooks.Count -gt 0) { if ($status -ceq 'ok') { $status = 'warn' }; $msg += '; hooks failed: ' + ($failedHooks -join ', ') }
    if ($script:Consistency -ceq 'inconsistent') { if ($status -ceq 'ok') { $status = 'warn' }; $msg += '; VSS writer in failed state' }

    # ------------------------------------------------------------ system state + bare-metal image
    if ($ImgMode -cne 'off') {
        Invoke-Wbadmin 'systemstate' $srcDrives
        Invoke-Wbadmin 'image' $srcDrives
        if ($script:StepErrors.Count -gt 0) { $status = 'error'; $msg += '; ' + ($script:StepErrors -join '; ') }
    }

    # ------------------------------------------------------------ retention + validation
    $forget = @('forget', '--host', $J.host, '--keep-daily', [string]$J.keep_daily, '--keep-weekly', [string]$J.keep_weekly,
        '--keep-monthly', [string]$J.keep_monthly)
    if ($J.prune) { $forget += '--prune' }
    Log ('retention: ' + ($forget -join ' '))
    R $forget | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
    if ($script:LastExit -ne 0) { $status = 'warn'; $msg += '; retention failed' }

    $check = @('check')
    if ($J.check_subset) { $check += "--read-data-subset=$($J.check_subset)" }
    Log ('validation: ' + ($check -join ' '))
    R $check | ForEach-Object { Add-Content -Path $LogFile -Value $_ }
    if ($script:LastExit -ne 0) {
        $status = 'error'; $msg += '; REPOSITORY CHECK FAILED - do not trust this repo until investigated'
    } else {
        $msg += '; check ok'
        if ($J.check_subset) { $msg += " (read $($J.check_subset) of data)" }
    }

    $snaps = R @('snapshots', '--host', $J.host, '--json')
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
    if ($script:PollJob) { try { Stop-Job $script:PollJob -ErrorAction SilentlyContinue; Remove-Job $script:PollJob -Force -ErrorAction SilentlyContinue } catch { } }
    try { Remove-SqlStaging } catch { }
    try { Remove-DockerExport } catch { }
    try { Remove-WsbDir } catch { }
    try { $mutex.ReleaseMutex() } catch { }
    Remove-Item $LogFile -Force -ErrorAction SilentlyContinue
    Remove-Item $CancelFlag -Force -ErrorAction SilentlyContinue
}

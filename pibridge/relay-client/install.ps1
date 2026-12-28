# Install / UPDATE the rmm-relay extension for pi and/or OMP (`omp`) (Windows PowerShell 5.1+ or PowerShell 7).
#   irm https://api.blueuc.com/pi/relay/v1/client/install.ps1 | iex
# Targets are auto-detected. To choose: $env:PI_RMM_CLIENT_TARGETS = "pi,omp"
# Safe to re-run at any time: it replaces the extension in place, keeps your sign-in
# (rmm-relay.json is NOT touched) and backs up what it replaces.
# After it finishes: restart pi / omp (your sign-in is kept), then check with /rmm-status.
$ErrorActionPreference = "Stop"
$base = if ($env:PI_RMM_RELAY_URL) { $env:PI_RMM_RELAY_URL.TrimEnd("/") } else { "https://api.blueuc.com/pi/relay/v1" }

# --- which harnesses --------------------------------------------------------
$targets = @()
if ($env:PI_RMM_CLIENT_TARGETS) {
  foreach ($t in ($env:PI_RMM_CLIENT_TARGETS -split ",")) {
    $name = $t.Trim().ToLowerInvariant()
    if (-not $name) { continue }
    if (@("pi", "omp") -notcontains $name) { throw "Unknown target '$name' in PI_RMM_CLIENT_TARGETS (use pi, omp)." }
    if ($targets -notcontains $name) { $targets += $name }
  }
}
if ($targets.Count -eq 0) {
  if ((Get-Command pi -ErrorAction SilentlyContinue) -or (Test-Path "$env:USERPROFILE\.pi\agent")) { $targets += "pi" }
  if ((Get-Command omp -ErrorAction SilentlyContinue) -or (Test-Path "$env:USERPROFILE\.omp\agent")) { $targets += "omp" }
  if ($targets.Count -eq 0) { $targets = @("pi") }
}
$agentDir = if ($env:PI_CODING_AGENT_DIR) { $env:PI_CODING_AGENT_DIR } else { Join-Path $env:USERPROFILE ".pi\agent" }  # pi
if ($env:PI_CODING_AGENT_DIR) {
  $ompDir = $env:PI_CODING_AGENT_DIR
} else {
  $ompRoot = Join-Path $env:USERPROFILE $(if ($env:PI_CONFIG_DIR) { $env:PI_CONFIG_DIR } else { ".omp" })
  $ompProfile = if ($env:OMP_PROFILE) { $env:OMP_PROFILE } else { $env:PI_PROFILE }
  if ($ompProfile) { $ompDir = Join-Path $ompRoot (Join-Path "profiles" (Join-Path $ompProfile "agent")) }
  else { $ompDir = Join-Path $ompRoot "agent" }
}

# --- repair a known-bad third-party manifest --------------------------------
# The npm package `remote-pi` declares pi's HOST-PROVIDED modules
# (@earendil-works/pi-coding-agent, pi-tui, typebox, ...) as runtime dependencies, so npm
# installs duplicate copies of pi itself and pi 0.99+ warns:
#   Host-provided extension packages must be declared in peerDependencies with a "*" range
#   Installed copies can bypass the extension loader and create duplicate runtime modules.
# The package is still 0.7.0 upstream with the same manifest, so fix it in place: declare them
# as peerDependencies and move the duplicate copies aside. Idempotent and never fatal.
$hostPkgs = @("@earendil-works/pi-coding-agent", "@earendil-works/pi-tui", "@earendil-works/pi-ai", "@earendil-works/pi-agent-core", "typebox")
$nm = Join-Path $agentDir "npm\node_modules"
$rpPkg = Join-Path $nm "remote-pi\package.json"
if (($targets -contains "pi") -and (Test-Path $rpPkg)) {
  try {
    $pkg = Get-Content -Raw -Path $rpPkg | ConvertFrom-Json
    $deps = $pkg.dependencies
    $bad = @()
    if ($deps) { foreach ($k in $hostPkgs) { if ($deps.PSObject.Properties.Name -contains $k) { $bad += $k } } }
    if ($bad.Count -gt 0) {
      $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
      Copy-Item $rpPkg "$rpPkg.bak-$stamp" -Force
      foreach ($k in $bad) { $pkg.dependencies.PSObject.Properties.Remove($k) }
      if (-not ($pkg.PSObject.Properties.Name -contains "peerDependencies")) {
        $pkg | Add-Member -NotePropertyName peerDependencies -NotePropertyValue ([pscustomobject]@{})
      }
      foreach ($k in $hostPkgs) {
        if ($pkg.peerDependencies.PSObject.Properties.Name -contains $k) { $pkg.peerDependencies.$k = "*" }
        else { $pkg.peerDependencies | Add-Member -NotePropertyName $k -NotePropertyValue "*" }
      }
      $pkg | ConvertTo-Json -Depth 20 | Set-Content -Path $rpPkg -Encoding UTF8
      Write-Host ("rmm-relay: repaired remote-pi manifest -> peerDependencies: " + ($bad -join ", "))
      $aside = Join-Path $nm ".pi-host-dupes-$stamp"
      $moved = @()
      foreach ($name in @("@earendil-works", "typebox")) {
        $src = Join-Path $nm $name
        if (Test-Path $src) {
          New-Item -ItemType Directory -Force -Path $aside | Out-Null
          Move-Item -Force $src (Join-Path $aside $name)
          $moved += $name
        }
      }
      if ($moved.Count -gt 0) {
        Write-Host "rmm-relay: moved duplicate pi modules aside -> $aside"
        Write-Host "rmm-relay: (they are re-created by any later `pi install`; re-run this script if the warning returns)"
      }
    }
  } catch {
    Write-Host "rmm-relay: note: remote-pi repair skipped ($($_.Exception.Message))"
  }
}

# --- the extension itself ---------------------------------------------------
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$tmp = [IO.Path]::GetTempFileName()
Invoke-WebRequest -UseBasicParsing -Uri "$base/client/index.ts" -OutFile $tmp
$text = Get-Content -Raw -Path $tmp
if ($text -notmatch "rmm-relay - use your RMM") {
  Remove-Item $tmp -Force
  throw "Download did not look like the rmm-relay extension."
}
$newVer = if ($text -match 'const CLIENT_VERSION = "([^"]+)"') { $Matches[1] } else { "" }
$newProto = if ($text -match 'const PROTOCOL = ([0-9]+)') { $Matches[1] } else { "?" }
if (-not $newVer) { Remove-Item $tmp -Force; throw "Could not read the extension version from the download." }

$done = @()
$failed = @()
foreach ($label in $targets) {
  try {
    $root = if ($label -eq "omp") { $ompDir } else { $agentDir }
    $dir = Join-Path $root "extensions\rmm-relay"
    $target = Join-Path $dir "index.ts"
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    if (Test-Path $target) {
      $oldText = Get-Content -Raw -Path $target
      $oldVer = if ($oldText -match 'const CLIENT_VERSION = "([^"]+)"') { $Matches[1] } else { "" }
      if ($oldVer -eq $newVer -and $env:PI_RMM_RELAY_FORCE -ne "1") {
        Write-Host "rmm-relay already up to date (v$newVer, protocol $newProto) -> $target"
        Write-Host "(set PI_RMM_RELAY_FORCE=1 to reinstall anyway)"
        $done += $label
        continue
      }
      $bak = "$target.bak-" + (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
      Copy-Item $target $bak -Force
      if ($oldVer) { Write-Host "rmm-relay: updating v$oldVer -> v$newVer" }
    }
    Copy-Item -Force $tmp $target
    Write-Host "Installed rmm-relay v$newVer (protocol $newProto) [$label] -> $target"
    $done += $label
  } catch {
    Write-Host "rmm-relay: install FAILED for $label ($($_.Exception.Message))"
    $failed += $label
  }
}
Remove-Item $tmp -Force
# throw, not exit: under `irm | iex`, exit would close the user's shell.
if ($done.Count -eq 0) { throw "rmm-relay: nothing could be installed." }
if (($targets -contains "pi") -and -not (Get-Command pi -ErrorAction SilentlyContinue)) {
  Write-Host ""
  Write-Host "NOTE: the 'pi' command was not found on your PATH."
  Write-Host "      Install Node.js 22.19+ (https://nodejs.org) and Git for Windows, then run:"
  Write-Host "        npm install -g --ignore-scripts @earendil-works/pi-coding-agent"
}
if (($targets -contains "omp") -and -not (Get-Command omp -ErrorAction SilentlyContinue)) {
  Write-Host ""
  Write-Host "NOTE: the 'omp' command was not found on your PATH. Install OMP with:"
  Write-Host "        irm https://omp.sh/install.ps1 | iex"
}
Write-Host ("Next: restart " + ($done -join " and ") + " if running, then start it. Your sign-in is kept.")
Write-Host "      Run  /rmm-login   then  /group <it|coding|coder-auto>"
Write-Host "      Check what you are running with:  /rmm-status"
Write-Host "      On a computer with both pi and omp, sign in inside pi first - omp reuses the pi sign-in file."
Write-Host "      (Sign in inside omp instead only if you do not use pi.)"
if ($failed.Count -gt 0) { Write-Host ("rmm-relay: NOT installed for: " + ($failed -join ", ")) }

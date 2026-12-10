# Used by test_runner_script.py. Prints one violation per line, nothing when clean.
param([string]$Path)
$errs = $null; $tok = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tok, [ref]$errs)
foreach ($e in $errs) { "PARSE $($e.Message) line $($e.Extent.StartLineNumber)" }
$jobCmds = 'Stop-Job', 'Remove-Job', 'Receive-Job', 'Wait-Job', 'Get-Job'
$cmds = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $true)
foreach ($c in $cmds) {
    $name = $c.GetCommandName()
    if (-not $name) { continue }
    $real = $name
    $al = Get-Alias -Name $name -ErrorAction SilentlyContinue
    if ($al) { $real = $al.Definition }
    if ($jobCmds -notcontains $real) { continue }
    # any bare positional argument binds to -Id / -Name: forbidden, -Job/-Id/-Name must be named
    $els = $c.CommandElements
    for ($i = 1; $i -lt $els.Count; $i++) {
        $el = $els[$i]
        if ($el -is [System.Management.Automation.Language.CommandParameterAst]) {
            if (-not $el.Argument) {   # the next element is this parameter's value, unless it is a switch
                $pi = (Get-Command $real).Parameters[$el.ParameterName]
                if (-not $pi) { $pi = (Get-Command $real).Parameters.Values | Where-Object { $_.Name -like "$($el.ParameterName)*" } | Select-Object -First 1 }
                if ($pi -and $pi.ParameterType -ne [switch]) { $i++ }
            }
            continue
        }
        "POSITIONAL $real arg '$($el.Extent.Text)' line $($el.Extent.StartLineNumber)"
    }
}
# a function named like an alias/cmdlet is never called: aliases win (function R -> alias r = Invoke-History)
$fns = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
foreach ($f in $fns) {
    if (Get-Alias -Name $f.Name -ErrorAction SilentlyContinue) { "SHADOWED function $($f.Name) is hidden by an alias, line $($f.Extent.StartLineNumber)" }
}
# ---- return-value pollution (the "every backup inconsistent" bug): Log writes to the OUTPUT stream, so a function that
# calls it bare AND returns a value hands back @(log lines..., value): a non-empty array is always truthy.
# Inside value-returning functions diagnostics go through Note (host + file, no output stream) or `Log ... | Out-Null`.
$FA = [System.Management.Automation.Language.FunctionDefinitionAst]
function Get-Own($f, [type]$type, [scriptblock]$pred) {
    # nodes of a function body that belong to it and not to a function nested in it
    $f.Body.FindAll({ param($n) ($n -is $type) -and (& $pred $n) -and ($n.Parent) }, $true) | Where-Object {
        $a = $_.Parent; while ($a -and -not ($a -is $FA)) { $a = $a.Parent }
        $a -eq $f
    }
}
function Test-Swallowed($c) {   # command is piped into something (Out-Null, Out-Host ...) rather than emitting
    $p = $c.Parent
    return ($p -is [System.Management.Automation.Language.PipelineAst] -and $p.PipelineElements.Count -gt 1 -and $p.PipelineElements[0] -eq $c)
}
$emitters = 'Invoke-Merged', 'Invoke-Tool', 'Invoke-Restic', 'Invoke-Sql', 'Invoke-DockerQuiet', 'robocopy.exe', 'robocopy', 'icacls.exe', 'vssadmin.exe', 'wbadmin.exe'
$bareLog = @{}
foreach ($f in $fns) {
    if ($f.Name -in 'Log', 'Note') { continue }
    $rets = @(Get-Own $f ([System.Management.Automation.Language.ReturnStatementAst]) { param($n) $null -ne $n.Pipeline })
    $logs = @(Get-Own $f ([System.Management.Automation.Language.CommandAst]) { param($n) $n.GetCommandName() -in 'Log', 'Write-Output' } | Where-Object { -not (Test-Swallowed $_) })
    if ($logs.Count -gt 0) { $bareLog[$f.Name] = $logs }
    if ($rets.Count -gt 0 -and $logs.Count -gt 0) {
        "LOGRETURN function $($f.Name) (line $($f.Extent.StartLineNumber)) has a return value and a bare $($logs[0].GetCommandName()) at line $($logs[0].Extent.StartLineNumber): its result would carry the log lines; use Note"
    }
    if ($rets.Count -gt 0) {
        $em = @(Get-Own $f ([System.Management.Automation.Language.CommandAst]) { param($n) $n.GetCommandName() -in $emitters } | Where-Object {
            -not (Test-Swallowed $_) -and ($_.Parent -is [System.Management.Automation.Language.PipelineAst]) -and ($_.Parent.Parent -is [System.Management.Automation.Language.StatementBlockAst] -or $_.Parent.Parent -is [System.Management.Automation.Language.NamedBlockAst]) })
        foreach ($e in $em) { "WARN function $($f.Name) returns a value and calls $($e.GetCommandName()) as a bare statement at line $($e.Extent.StartLineNumber) (add | Out-Null or assign it)" }
    }
}
# a function that emits log lines must not be used as a value: assigned, in parentheses, in if/while, or inside @()/$()
foreach ($c in $cmds) {
    $n = $c.GetCommandName()
    if (-not $n -or -not $bareLog.ContainsKey($n)) { continue }
    $p = $c.Parent
    if (-not ($p -is [System.Management.Automation.Language.PipelineAst])) { continue }
    $q = $p.Parent
    $used = ($q -is [System.Management.Automation.Language.AssignmentStatementAst]) -or ($q -is [System.Management.Automation.Language.ParenExpressionAst]) -or
        ($q -is [System.Management.Automation.Language.IfStatementAst]) -or ($q -is [System.Management.Automation.Language.WhileStatementAst]) -or
        (($q -is [System.Management.Automation.Language.StatementBlockAst]) -and ($q.Parent -is [System.Management.Automation.Language.ArrayExpressionAst] -or $q.Parent -is [System.Management.Automation.Language.SubExpressionAst]))
    if ($used) { "LOGCONSUMED $n emits log lines on the output stream but its value is used at line $($c.Extent.StartLineNumber)" }
}

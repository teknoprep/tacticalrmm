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

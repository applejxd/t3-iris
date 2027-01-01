param(
    [ValidateSet('Install', 'Start', 'Status')]
    [string]$Mode = 'Status',
    [string]$Distro = 'Ubuntu',
    [ValidatePattern('^([01][0-9]|2[0-3]):[0-5][0-9]$')]
    [string]$At = '08:30'
)
$ErrorActionPreference = 'Stop'
$taskName = 'Iris-Friction-Collect'
if ($Mode -eq 'Start') {
    Start-ScheduledTask -TaskName $taskName
    return
}
if ($Mode -eq 'Status') {
    $task = Get-ScheduledTask -TaskName $taskName
    $info = Get-ScheduledTaskInfo -InputObject $task
    [pscustomobject]@{
        TaskName = $task.TaskName
        State = $task.State
        LastRunTime = $info.LastRunTime
        LastTaskResult = $info.LastTaskResult
        NextRunTime = $info.NextRunTime
    } | Format-List
    return
}

$repo = Split-Path -Parent $PSScriptRoot
$workspace = Join-Path $repo 'workspace'
if ($env:IRIS_WORKSPACE_DIR) {
    $workspace = (Resolve-Path -LiteralPath $env:IRIS_WORKSPACE_DIR).Path
}
if (-not (Test-Path -LiteralPath (Join-Path $workspace 'ops') -PathType Container)) {
    throw 'Initialize the Windows Iris workspace before registering the task.'
}
$python = & py.exe -3 -c 'import sys; print(sys.executable)'
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Python 3 launcher did not resolve an executable.'
}
$scriptPath = Join-Path $PSScriptRoot 'friction_snapshot.py'
foreach ($arg in @($scriptPath, $workspace, $Distro)) {
    if (-not $arg -or $arg -match '["\r\n]' -or $arg.EndsWith('\')) { throw 'Invalid scheduled task argument.' }
}
$arguments = '"{0}" run-windows --workspace "{1}" --wsl-distro "{2}"' -f $scriptPath, $workspace, $Distro
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $repo
$time = [Datetime]::Today.Add([Timespan]::ParseExact($At, 'hh\:mm', [cultureinfo]::InvariantCulture))
$trigger = New-ScheduledTaskTrigger -Daily -At $time
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$account = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
# Install は新設専用。-Force を付けないので、同名タスクがあれば置き換えずに失敗する。
Register-ScheduledTask -TaskName $taskName -Description 'Collect sanitized Windows and WSL friction counts for Iris.' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -ErrorAction Stop | Select-Object TaskName, State

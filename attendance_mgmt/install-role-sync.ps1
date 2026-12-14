[CmdletBinding(SupportsShouldProcess)]
param()

$ErrorActionPreference = 'Stop'
$taskName = 'AttendFlow Role Synchronization'
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$launcher = Join-Path $PSScriptRoot 'sync_terminal_roles.cmd'
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw 'The role worker launcher is missing.'
}
& $launcher --help | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw 'Python 3.12 or the AttendFlow dependencies are unavailable.'
}
$engine = Join-Path $PSHOME 'powershell.exe'
if (-not (Test-Path -LiteralPath $engine)) {
    $engine = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
}
$arguments = '-NoProfile -NonInteractive -WindowStyle Hidden -Command "& ''.\sync_terminal_roles.cmd''; exit $LASTEXITCODE"'
$action = New-ScheduledTaskAction -Execute $engine -Argument $arguments -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 100 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
$existing = Get-ScheduledTask -TaskName 'AttendFlow Role Synchronization*' | Where-Object TaskName -eq $taskName
if ($existing -and ($existing.Actions.WorkingDirectory -ne $PSScriptRoot -or $existing.Actions.Arguments -ne $arguments)) {
    throw 'An unrelated scheduled task already uses this name. Review it in Task Scheduler.'
}
if ($PSCmdlet.ShouldProcess($taskName, 'Install the AttendFlow worker at Windows sign-in')) {
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Check verified AttendFlow roles using the Django Admin synchronization interval.' -Force | Select-Object TaskName, State
}

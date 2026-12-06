# Registers (or updates) the two Windows Task Scheduler tasks that run the
# archive scripts inside WSL. WSL doesn't need to be open: the task starts it.
#
# Run once from PowerShell as yourself (not as administrator):
#
#   powershell.exe -ExecutionPolicy Bypass -File \\wsl.localhost\Ubuntu\home\liuwllm\ltc-visualizer\archive\laptop\register-tasks.ps1
#
# Safe to rerun (tasks are replaced). Parameters override the defaults, e.g.
#   ... register-tasks.ps1 -PullTime 15:00 -MoveTime 20:00 -WakeToRun
param(
    [string]$Distro = "Ubuntu",
    [string]$LinuxUser = "liuwllm",
    [string]$ScriptDir = "/home/liuwllm/ltc-visualizer/archive/laptop",
    [string]$PullTime = "15:00",
    [string]$MoveTime = "20:00",
    [TimeSpan]$PullTimeLimit = (New-TimeSpan -Hours 4 -Minutes 30),  # ends before the move
    [TimeSpan]$MoveTimeLimit = (New-TimeSpan -Hours 6),
    [switch]$WakeToRun
)

$ErrorActionPreference = "Stop"
$conhost = Join-Path $env:WINDIR "System32\conhost.exe"
$folder = "\LTC archive\"

function Register-ArchiveTask([string]$Name, [string]$Script, [string]$At, [TimeSpan]$Limit) {
    # Hidden console: conhost --headless runs wsl.exe without a window.
    $action = New-ScheduledTaskAction -Execute $conhost `
        -Argument "--headless wsl.exe -d $Distro -u $LinuxUser --exec bash $ScriptDir/$Script"
    $trigger = New-ScheduledTaskTrigger -Daily -At $At
    $settingsArgs = @{
        StartWhenAvailable         = $true   # run after a missed start
        AllowStartIfOnBatteries    = $true
        DontStopIfGoingOnBatteries = $true
        MultipleInstances          = "IgnoreNew"
        ExecutionTimeLimit         = $Limit
        WakeToRun                  = [bool]$WakeToRun
    }
    $settings = New-ScheduledTaskSettingsSet @settingsArgs
    # Only while I'm logged on: WSL distros belong to my Windows account, and
    # the low-storage message box needs my desktop.
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
        -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $Name -TaskPath $folder -Action $action `
        -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
    Write-Host "Registered '$folder$Name' daily at $At (time limit $Limit)"
}

Register-ArchiveTask "LTC pull" "pull.sh" $PullTime $PullTimeLimit
Register-ArchiveTask "LTC move" "move.sh" $MoveTime $MoveTimeLimit
Write-Host "Run one now with: Start-ScheduledTask -TaskPath '$folder' -TaskName 'LTC pull'"

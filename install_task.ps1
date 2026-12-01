# Registers a daily run (default 08:00, an hour after the day's spreadsheet lands in Drive).
# Idempotent. Wakes a sleeping laptop to run it, runs on battery, and catches up after boot if the PC was off.
param([string]$At = "08:00")
$python = (Get-Command python).Source
$action = New-ScheduledTaskAction -Execute $python -Argument "run_weekly.py" -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Daily -At $At
# On a laptop the defaults refuse to start on battery and stop the run if the charger is pulled, so an 08:00
# run on battery would simply not happen and nothing would say why. -WakeToRun brings the machine out of sleep
# at the trigger time; -RunOnlyIfNetworkAvailable holds the start until the network is back, which takes a few
# seconds after a wake and is the difference between a clean run and "Drive could not be reached".
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -RunOnlyIfNetworkAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Register-ScheduledTask -TaskName "AutomationFace Daily Cycle" -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "Registered daily task at $At (wakes the PC). Remove: Unregister-ScheduledTask -TaskName 'AutomationFace Daily Cycle'"

# A wake only happens if Windows allows wake timers, and the setting is per power source. Report it rather than
# change a system-wide power policy without being asked.
$query = powercfg /query SCHEME_CURRENT SUB_SLEEP BD3B718A-0680-4D9D-8AB2-E1D2B4AC806D | Out-String
$index = [regex]::Matches($query, "0x[0-9a-fA-F]{8}") | ForEach-Object { [Convert]::ToInt32($_.Value, 16) }
if ($index.Count -ge 2) {
    $ac, $dc = $index[-2], $index[-1]        # the last two values are the current AC and DC settings
    if ($ac -eq 0) { Write-Warning "Wake timers are DISABLED while plugged in; the 08:00 wake will not happen. Fix: powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP BD3B718A-0680-4D9D-8AB2-E1D2B4AC806D 1; powercfg /setactive SCHEME_CURRENT" }
    if ($dc -eq 0) { Write-Warning "Wake timers are DISABLED on battery; the 08:00 wake will not happen when unplugged. Fix: powercfg /setdcvalueindex SCHEME_CURRENT SUB_SLEEP BD3B718A-0680-4D9D-8AB2-E1D2B4AC806D 1; powercfg /setactive SCHEME_CURRENT" }
}

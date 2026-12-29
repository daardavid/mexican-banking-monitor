# Create the dedicated runner clone and the daily Windows task.
# Remove later with: Unregister-ScheduledTask -TaskName "MBM tasas diarias"
param(
    [string]$RunnerHome = "C:\Code\mbm-tasas-runner",
    [string]$At = "09:00",
    [string]$TaskName = "MBM tasas diarias"
)
$ErrorActionPreference = "Stop"

$repo = Join-Path $RunnerHome "repo"
New-Item -ItemType Directory -Force (Join-Path $RunnerHome "logs"), (Join-Path $RunnerHome "state") | Out-Null
if (-not (Test-Path (Join-Path $repo ".git"))) {
    git clone --quiet https://github.com/daardavid/mexican-banking-monitor.git $repo
    if ($LASTEXITCODE -ne 0) { throw "git clone failed" }
}
Set-Content -Path (Join-Path $RunnerHome ".mbm-runner") -Value "dedicated runner; its repo is reset on every run" -Encoding ascii

$bash = Join-Path $env:ProgramFiles "Git\bin\bash.exe"
$script = (Join-Path $repo "scripts\local_savings_rates.sh") -replace "\\", "/"
# conhost --headless keeps the console window hidden.
$action = New-ScheduledTaskAction -Execute "conhost.exe" -Argument "--headless `"$bash`" `"$script`""
$trigger = New-ScheduledTaskTrigger -Daily -At $At
# StartWhenAvailable runs a missed schedule as soon as the computer is on again.
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Force -Description "Lee las tasas de ahorro y las publica en la rama datos." | Out-Null
Write-Output "registered '$TaskName' daily at $At; logs in $RunnerHome\logs"

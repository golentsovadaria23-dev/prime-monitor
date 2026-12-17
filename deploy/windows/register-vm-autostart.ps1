# Автозапуск виртуальной машины с сервером ПРАЙМ при включении Windows.
#
# Создаёт задачу в Планировщике заданий: при старте компьютера, ещё до входа
# в систему, через минуту запускается VBoxManage startvm <VM> --type headless
# (без окна). Задача работает от вашей учётной записи Windows: машины
# VirtualBox принадлежат пользователю, от SYSTEM их не видно.
#
# Запуск: PowerShell от имени администратора, из папки с этим файлом:
#   powershell -ExecutionPolicy Bypass -File .\register-vm-autostart.ps1 -VmName Prime_Monitor_Server
#
# Windows один раз спросит пароль вашей учётной записи: он нужен Планировщику,
# чтобы запускать задачу без входа в систему. Скрипт его не сохраняет и не выводит.

param(
    [string]$VmName = "Prime_Monitor_Server",
    [string]$TaskName = "PRIME VM autostart"
)

$ErrorActionPreference = "Stop"

$vbox = Join-Path $env:ProgramFiles "Oracle\VirtualBox\VBoxManage.exe"
if (-not (Test-Path $vbox)) {
    throw "Не найден $vbox. Установите VirtualBox или поправьте путь в скрипте."
}

$vms = & $vbox list vms
if (-not ($vms -match "^`"$([regex]::Escape($VmName))`"")) {
    throw "VirtualBox не знает машину '$VmName'. Есть такие: `n$($vms -join "`n")"
}

$user = "$env:USERDOMAIN\$env:USERNAME"
$cred = Get-Credential -UserName $user -Message "Пароль Windows для запуска задачи без входа в систему"

$action = New-ScheduledTaskAction -Execute $vbox -Argument "startvm `"$VmName`" --type headless"
$trigger = New-ScheduledTaskTrigger -AtStartup
$trigger.Delay = "PT1M"
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -User $user -Password $cred.GetNetworkCredential().Password -RunLevel Limited -Force | Out-Null

Write-Host "Задача '$TaskName' создана: при включении Windows машина '$VmName' стартует без окна."
Write-Host "Проверить сейчас:  Start-ScheduledTask -TaskName '$TaskName'; затем  & '$vbox' list runningvms"

# Компьютер не должен засыпать: иначе виртуальная машина замирает вместе с ним.
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
Write-Host "Сон и гибернация от сети отключены (powercfg)."

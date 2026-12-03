# Instalación / actualización de la CARTERA intradía (QQQ EWMAC + USDJPY) en el VPS Windows (Darwinex MT5).
# Sustituye al motor de la S27: para y desactiva la tarea "CarverLive".
#
# Uso en PowerShell como administrador, con MT5 abierto y conectado a la cuenta en la que se va a operar:
#   iwr https://raw.githubusercontent.com/dgarciagud/Forex/ccr-cc40f003-7upz2d/live/install_cartera.ps1 -OutFile $env:TEMP\install_cartera.ps1
#   powershell -ExecutionPolicy Bypass -File $env:TEMP\install_cartera.ps1 -Mode live
#
# Parámetros (sólo al CREAR la configuración, o con -ResetConfig):
#   -Mode    dry_run (por defecto) | live
#   -ResetConfig  rehace C:\Carver\config_cartera.toml desde la plantilla
#
# Estructura: C:\Carver\app (código, se reemplaza), C:\Carver\config_cartera.toml (se conserva),
#             C:\Carver\state y logs (se conservan). expect_server y expect_login se fijan a la cuenta abierta en MT5.

param(
    [ValidateSet("dry_run", "live")][string]$Mode = "dry_run",
    [switch]$ResetConfig
)
$ErrorActionPreference = "Stop"
$Branch = "ccr-cc40f003-7upz2d"
$Base = "C:\Carver"
$App = Join-Path $Base "app"
$Cfg = Join-Path $Base "config_cartera.toml"
$Mt5 = "C:\Program Files\Darwinex MetaTrader 5\terminal64.exe"
$TaskName = "CarverCartera"
$OldTask = "CarverLive"

function Step($msg) { Write-Host "`n=== $msg ===" -ForegroundColor Cyan }

Step "1. Comprobaciones"
$Python = (Get-Command python -ErrorAction Stop).Source
& $Python -c "import sys; assert sys.version_info >= (3, 11), 'hace falta Python 3.11 o superior'"
if ($LASTEXITCODE -ne 0) { throw "Python 3.11+ requerido" }
if (-not (Test-Path $Mt5)) { throw "No encuentro MT5 en $Mt5" }
New-Item -ItemType Directory -Force $Base | Out-Null

Step "2. Parar la S27 (tarea $OldTask) y la cartera si ya estaba en marcha"
foreach ($t in $OldTask, $TaskName) {
    $task = $null
    try { $task = Get-ScheduledTask -TaskName $t -ErrorAction Stop } catch { $task = $null }
    if ($null -eq $task) { Write-Host "no existe la tarea '$t': nada que parar"; continue }
    try { Stop-ScheduledTask -TaskName $t -ErrorAction Stop } catch { Write-Host "aviso al parar '$t': $($_.Exception.Message)" }
    if ($t -eq $OldTask) {
        try { Disable-ScheduledTask -TaskName $t -ErrorAction Stop | Out-Null; Write-Host "tarea '$t' (S27) parada y desactivada" }
        catch { Write-Host "aviso al desactivar '$t': $($_.Exception.Message)" }
    }
}
$otras = @(Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object { $_.TaskName -like "*Carver*" -and $_.TaskName -ne $TaskName })
if ($otras.Count) { Write-Host "otras tareas con 'Carver' (revisa que no lancen la S27):" ($otras.TaskName -join ", ") -ForegroundColor Yellow }
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*live.engine*" -or $_.CommandLine -like "*live.cartera*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Write-Host "parado PID $($_.ProcessId) (o ya había terminado)" }
Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" |
    Where-Object { $_.CommandLine -like "*run_forever.bat*" -or $_.CommandLine -like "*run_cartera.bat*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Write-Host "S27: procesos de live.engine parados (si había alguno); su tarea, si existe, queda desactivada (no se borra)"

Step "3. Descargar el código (rama $Branch)"
$Zip = Join-Path $env:TEMP "forex.zip"
$Tmp = Join-Path $env:TEMP "forex_extract"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Invoke-WebRequest "https://github.com/dgarciagud/Forex/archive/refs/heads/$Branch.zip" -OutFile $Zip -UseBasicParsing
if (Test-Path $Tmp) { Remove-Item $Tmp -Recurse -Force }
Expand-Archive $Zip -DestinationPath $Tmp
if (Test-Path $App) { Remove-Item $App -Recurse -Force }
Move-Item (Get-ChildItem $Tmp | Select-Object -First 1).FullName $App
Remove-Item $Zip, $Tmp -Recurse -Force
Remove-Item (Join-Path $App "data") -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "código en $App"

Step "4. Paquetes de Python"
& $Python -m pip install --quiet --upgrade MetaTrader5 pandas numpy pytest
if ($LASTEXITCODE -ne 0) { throw "pip falló" }

Step "5. Configuración"
if ($ResetConfig -or -not (Test-Path $Cfg)) {
    $acc = (& $Python -c "import MetaTrader5 as m; m.initialize(path=r'$Mt5') or exit(1); a=m.account_info(); print(a.server, a.login); m.shutdown()").Trim()
    if (-not $acc) { throw "No puedo leer la cuenta de MT5: ábrelo e inicia sesión" }
    $server, $login = $acc.Split(" ")
    $text = Get-Content (Join-Path $App "live\config_cartera.toml") -Raw -Encoding UTF8
    $text = $text -replace '(?m)^mode = "(live|dry_run)"', "mode = `"$Mode`""
    $text = $text -replace '(?m)^path = ""', "path = '$Mt5'"
    $text = $text -replace '(?m)^expect_server = "[^"]*"', "expect_server = `"$server`""
    $text = $text -replace '(?m)^expect_login = 0', "expect_login = $login"
    [IO.File]::WriteAllText($Cfg, $text, (New-Object Text.UTF8Encoding $false))
    Write-Host "creada $Cfg  (modo $Mode, servidor $server, cuenta $login)"
} else {
    Write-Host "se conserva tu $Cfg (usa -ResetConfig para rehacerla)"
}
Select-String -Path $Cfg -Pattern '^(mode|capital_eur|expect_server|expect_login|max_leverage\w*|enabled\w*) ' | ForEach-Object { $_.Line }

Step "6. Pruebas"
Push-Location $App
& $Python -m pytest live\tests -q
$tests = $LASTEXITCODE
Pop-Location
if ($tests -ne 0) { throw "las pruebas fallan; no se instala el arranque automático" }

Step "7. Estado contra tu MT5 (sólo lectura, no opera)"
Push-Location $App
& $Python -m live.cartera --config $Cfg --status
$st = $LASTEXITCODE
Pop-Location
if ($st -ne 0) { throw "el estado falla (símbolos, cuenta o datos): revisa el mensaje; no se instala el arranque" }

Step "8. Arranque automático y reinicio si se cae"
$Bat = Join-Path $Base "run_cartera.bat"
@"
@echo off
rem Cartera intradía de Carver: se reinicia sola si se cae. Configuración: $Cfg
cd /d $App
if not exist $Base\logs mkdir $Base\logs
:loop
"$Python" -m live.cartera --config $Cfg
echo [%date% %time%] la cartera se ha detenido; reinicio en 30 s >> $Base\logs\reinicios_cartera.log
timeout /t 30 /nobreak > nul
goto loop
"@ | Set-Content -Path $Bat -Encoding ASCII
$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$Bat`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "tarea '$TaskName' creada y arrancada"

Step "9. Energía: sin suspensión ni hibernación"
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /hibernate off 2>$null

if ($Mode -eq "live") {
    Write-Host "`nIMPORTANTE: en MT5 activa 'Algo Trading'; sin él no se envían órdenes." -ForegroundColor Yellow
}
Step "Listo"
Write-Host "Cartera en marcha en modo:" ((Select-String -Path $Cfg -Pattern '^mode = "(live|dry_run)"').Line -replace '\s*#.*$', '')
Write-Host "Registros: $Base\logs\cartera.log y cartera_acciones.csv   |   Parar: archivo $Base\STOP (con 'flat' cierra todo)"
Write-Host "Actualizar: vuelve a ejecutar este script (conserva config_cartera.toml, state y logs)."

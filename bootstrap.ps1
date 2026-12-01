# Подготовка компьютера и запуск мастера. Вызывается из start.bat (Windows PowerShell 5.1 и новее).
# Один вопрос y/n в начале: что будет скачано и установлено, потом всё делается само.
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$WizardArgs)

$ErrorActionPreference = "Continue"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

$PyVersion = "3.12.8"
$venvPy = Join-Path $here ".venv\Scripts\python.exe"
$dryRun = ($env:MAXTG_DRY_RUN -eq "1")            # только для проверок кода: скачать и проверить подпись, но не устанавливать
$fakeNoPython = ($env:MAXTG_FAKE_NO_PYTHON -eq "1")  # только для проверок кода

function Say([string]$t = "") { Write-Host $t }

# Настоящая архитектура компьютера (32-битная оболочка на 64-битной системе сообщает x86 в первой переменной)
$arch = $env:PROCESSOR_ARCHITECTURE
if ($env:PROCESSOR_ARCHITEW6432) { $arch = $env:PROCESSOR_ARCHITEW6432 }
$officialRoot = Join-Path $env:LOCALAPPDATA "Programs\Python"

function Stop-Here([string]$msg) {
    Say ""
    Say $msg
    exit 1
}

# Проверяет, что exe запускается и версия Python от 3.10 до 3.$maxMinor. Возвращает путь к python.exe или $null.
# Для готовой рабочей папки верхняя граница не нужна (99), для выбора Python под новую папку берём 3.13:
# у слишком новых версий Python нужные пакеты ещё не всегда успевают выпустить готовые сборки.
function Test-PyExe([string]$exe, [string[]]$pre, [int]$maxMinor = 99) {
    try {
        $out = & $exe @pre "-c" "import sys; print(sys.executable); print(int((3,10) <= sys.version_info[:2] <= (3,$maxMinor)))" 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        $lines = @($out)
        if ($lines.Count -ge 2 -and "$($lines[1])".Trim() -eq "1") { return "$($lines[0])".Trim() }
    } catch {}
    return $null
}

$MaxPyMinor = 13

function Find-Python {
    if ($fakeNoPython) { return $null }
    foreach ($v in @("3.13", "3.12", "3.11", "3.10")) {
        $r = Test-PyExe "py" @("-$v") $MaxPyMinor; if ($r) { return $r }
    }
    foreach ($n in @("python", "python3")) {
        $r = Test-PyExe $n @() $MaxPyMinor; if ($r) { return $r }
    }
    $dirs = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python" -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending
    foreach ($d in $dirs) {
        $exe = Join-Path $d.FullName "python.exe"
        if (Test-Path $exe) { $r = Test-PyExe $exe @() $MaxPyMinor; if ($r) { return $r } }
    }
    return $null
}

function Test-Packages {
    try {
        & $venvPy -c "import aiohttp, pymax" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

# Официальный Python, который ставит эта программа (для вашей учётной записи, без прав администратора)
$officialTag = "Python" + (($PyVersion -split "\.")[0..1] -join "")
$officialSuffix = switch ($arch) { "ARM64" { "-arm64" } "x86" { "-32" } default { "" } }
$officialDir = Join-Path $officialRoot "$officialTag$officialSuffix"

function Find-OfficialPython {
    $exe = Join-Path $officialDir "python.exe"
    if ((Test-Path $exe) -and (Test-PyExe $exe @() $MaxPyMinor)) { return $exe }
    return $null
}

function Install-OfficialPython {
    $installer = switch ($arch) {
        "ARM64" { "python-$PyVersion-arm64.exe" }
        "x86"   { "python-$PyVersion.exe" }
        default { "python-$PyVersion-amd64.exe" }
    }
    Say ""
    Say "Скачиваю установщик Python ($installer)..."
    $tmp = Join-Path $env:TEMP $installer
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri "https://www.python.org/ftp/python/$PyVersion/$installer" -OutFile $tmp -UseBasicParsing
    } catch {
        Stop-Here ("Не удалось скачать установщик Python.`n  Что сделать: проверьте интернет, VPN или прокси и запустите start.bat снова.`n  Или установите Python вручную: https://www.python.org/downloads/ (отметьте «Add python.exe to PATH»).")
    }
    Say "Проверяю подпись файла..."
    $sig = Get-AuthenticodeSignature $tmp
    $subject = ""
    if ($sig.SignerCertificate) { $subject = $sig.SignerCertificate.Subject }
    if ($sig.Status -ne "Valid" -or $subject -notmatch "Python Software Foundation") {
        Remove-Item $tmp -ErrorAction SilentlyContinue
        Stop-Here "Скачанный файл не прошёл проверку подписи, установка отменена ради безопасности.`n  Что сделать: запустите start.bat ещё раз; если повторится, установите Python вручную с https://www.python.org/downloads/"
    }
    Say "Подпись верна (Python Software Foundation)."
    if ($dryRun) {
        Say "[проверка кода] установка Python пропущена."
        Remove-Item $tmp -ErrorAction SilentlyContinue
        exit 0
    }
    Say "Устанавливаю Python, это займёт 1-2 минуты..."
    $p = Start-Process -FilePath $tmp -ArgumentList @("/quiet", "InstallAllUsers=0", "PrependPath=0", "Include_launcher=0", "Include_test=0", "Include_doc=0") -Wait -PassThru
    Remove-Item $tmp -ErrorAction SilentlyContinue
    if ($p.ExitCode -ne 0) {
        Stop-Here "Установщик Python завершился с ошибкой (код $($p.ExitCode)).`n  Что сделать: установите Python вручную с https://www.python.org/downloads/ (отметьте «Add python.exe to PATH») и запустите start.bat снова."
    }
}

# ---- что уже есть
$venvOk = $false
$pkgsOk = $false
if (Test-Path $venvPy) {
    $venvOk = [bool](Test-PyExe $venvPy @())
    if ($venvOk) { $pkgsOk = Test-Packages }
}
$py = $null
if (-not $venvOk) { $py = Find-Python }

$needPython = (-not $venvOk) -and (-not $py)
$needVenv = -not $venvOk
$needPkgs = -not $pkgsOk

if ($needPython -or $needVenv -or $needPkgs) {
    Say ""
    Say ("-" * 66)
    Say "ПОДГОТОВКА КОМПЬЮТЕРА (один раз)"
    Say ("-" * 66)
    Say "Чтобы программа заработала, нужно сделать следующее:"
    Say ""
    if ($needPython) {
        Say "  [скачать и установить] Python $PyVersion"
        Say "      без него программа не работает; около 26 МБ с python.org."
        Say "      Ставится только для вашей учётной записи, права администратора не нужны."
        Say "      Перед установкой файл проверяется по подписи Python Software Foundation."
    } elseif ($py) {
        Say "  [уже есть] Python найден: $py"
    } else {
        Say "  [уже есть] Python"
    }
    if ($needVenv) {
        Say "  [создать]  рабочую папку .venv внутри папки программы (около 40 МБ на диске)."
    }
    if ($needPkgs) {
        Say "  [скачать]  пакеты aiohttp и maxapi-python с зависимостями, около 5 МБ с pypi.org."
        Say "      Если для вашего Python готовых пакетов не найдётся, программа сама поставит официальный"
        Say "      Python $PyVersion (около 26 МБ, тоже только для вашей учётной записи) и повторит установку."
    }
    Say ""
    Say "Больше ничего на компьютере не меняется."
    if ($needPython) { Say "Установка Python это единственное действие вне папки программы." }
    Say ""

    $ok = $false
    while ($true) {
        Write-Host "Выполнить? (y - да, n - нет): " -NoNewline
        if ($env:MAXTG_AUTOANSWER) { $line = $env:MAXTG_AUTOANSWER; Write-Host $line } else { $line = [Console]::ReadLine() }  # переменная только для проверок кода
        if ($null -eq $line) { Stop-Here "Ввод закрыт, ничего не сделано. Запустите start.bat снова." }
        $a = $line.Trim().ToLower()
        if ($a -in @("y", "yes", "д", "да")) { $ok = $true; break }
        if ($a -in @("n", "no", "н", "нет")) { break }
        Say "  Введите y или n."
    }
    if (-not $ok) {
        Stop-Here "Хорошо, ничего не сделано. Без этого программа работать не сможет.`nКогда будете готовы, запустите start.bat снова."
    }

    # ---- 1. Python
    if ($needPython) {
        Install-OfficialPython
        $py = Find-Python
        if (-not $py) {
            Stop-Here "Python установлен, но этому окну он пока не виден.`n  Что сделать: закройте это окно и запустите start.bat ещё раз."
        }
        Say "Python установлен: $py"
    }

    # ---- 2. рабочая папка
    if ($needVenv) {
        Say ""
        Say "Создаю рабочую папку..."
        if (Test-Path ".venv") { Remove-Item -Recurse -Force ".venv" -ErrorAction SilentlyContinue }
        & $py -m venv .venv
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) {
            Stop-Here "Не удалось создать рабочую папку.`n  Что сделать: перенесите папку программы туда, где есть права на запись (например, на рабочий стол), и запустите start.bat снова."
        }
    }

    # ---- 3. пакеты (diagnose.py сам пробует несколько способов и объясняет причину неудачи)
    if ($needPkgs) {
        Say ""
        Say "Скачиваю и устанавливаю пакеты..."
        $diag = Join-Path $here "diagnose.py"
        $req = Join-Path $here "requirements.txt"
        & $venvPy $diag install $req
        $rc = $LASTEXITCODE
        if ($rc -eq 2) {
            # для этого Python нет готовых пакетов: пробуем наш официальный Python (согласие на это дано в начале).
            # Пропускаем, только если рабочая папка уже построена именно на нём: повторять то же самое бессмысленно.
            $base = "$(& $venvPy -c 'import sys; print(sys.base_prefix)' 2>$null)".Trim().TrimEnd('\')
            if ((-not $base) -or ($base -ne $officialDir)) {
                Say ""
                Say "Ставлю официальный Python $PyVersion и повторяю установку."
                $off = Find-OfficialPython
                if (-not $off) {
                    Install-OfficialPython
                    $off = Find-OfficialPython
                }
                if (-not $off) {
                    Stop-Here "Python установлен, но не найден.`n  Что сделать: закройте это окно и запустите start.bat ещё раз."
                }
                Say "Пересоздаю рабочую папку..."
                if (Test-Path ".venv") { Remove-Item -Recurse -Force ".venv" -ErrorAction SilentlyContinue }
                & $off -m venv .venv
                if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) {
                    Stop-Here "Не удалось пересоздать рабочую папку.`n  Что сделать: пришлите файл data\diagnostic.txt тому, кто дал вам программу."
                }
                & $venvPy $diag install $req
                $rc = $LASTEXITCODE
            }
        }
        if ($rc -ne 0) {
            Stop-Here "Пакеты не установлены.`n  Что сделать: пришлите файл data\diagnostic.txt тому, кто дал вам программу."
        }
        Say "Пакеты установлены."
    }
    Say ""
    Say "Подготовка завершена."
}

& $venvPy (Join-Path $here "wizard.py") @WizardArgs
exit $LASTEXITCODE

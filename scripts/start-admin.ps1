# SPDX-License-Identifier: GPL-3.0-only
param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectRoot,
    [switch]$InstallOnly
)

$ErrorActionPreference = 'Stop'

function Stop-WithMessage {
    param([string]$Message)
    Write-Host $Message -ForegroundColor Red
    Read-Host 'Нажми Enter для выхода' | Out-Null
    exit 1
}

function Show-UpdateRecoveryError {
    param(
        [string]$ProjectRoot,
        [string]$ServiceDir,
        [string]$FallbackMessage
    )
    $installedVersion = 'unknown'
    $attemptedVersion = 'unknown'
    $serverVersion = 'unknown'
    $previousVersion = 'unknown'
    $backupPath = Join-Path $ProjectRoot '.runtime\updates\last-known-good'
    try {
        $manifest = Get-Content -LiteralPath (Join-Path $ProjectRoot 'version.json') -Raw | ConvertFrom-Json
        $installedVersion = [string]$manifest.version
    } catch {}
    try {
        $transaction = Get-Content -LiteralPath (Join-Path $ServiceDir 'update-transaction.json') -Raw | ConvertFrom-Json
        if ($transaction.version) { $attemptedVersion = [string]$transaction.version }
        if ($transaction.snapshot.server_version) { $serverVersion = [string]$transaction.snapshot.server_version }
        if ($transaction.snapshot.backup_dir) { $backupPath = [string]$transaction.snapshot.backup_dir }
    } catch {}
    try {
        $recovery = Get-Content -LiteralPath (Join-Path $backupPath 'recovery.json') -Raw | ConvertFrom-Json
        if ($recovery.attempted_version) { $attemptedVersion = [string]$recovery.attempted_version }
        if ($recovery.server_version) { $serverVersion = [string]$recovery.server_version }
        if ($recovery.previous_version) { $previousVersion = [string]$recovery.previous_version }
    } catch {}
    $logPath = Join-Path $ServiceDir 'service.log'
    $logTail = @()
    try { $logTail = @(Get-Content -LiteralPath $logPath -Tail 28 -ErrorAction Stop) } catch {}
    if ($logTail.Count -eq 0) { $logTail = @('Журнал службы недоступен. Полный путь: ' + $logPath) }
    $message = @(
        'Не удалось безопасно завершить установку обновления GraphSieve.'
        ''
        ('Установленная версия: ' + $installedVersion)
        ('Пытались установить: ' + $attemptedVersion)
        ('Версия GitHub: ' + $serverVersion)
        ('Предыдущая рабочая версия: ' + $previousVersion)
        ('Резервная копия: ' + $backupPath)
        ''
        'Последние строки журнала:'
        ($logTail -join [Environment]::NewLine)
        ''
        'Что делать:'
        '1. Не удаляй папку .runtime и резервную копию.'
        '2. Проверь service.log и backend.log.'
        '3. Не запускай новое обновление до восстановления рабочей версии.'
        ''
        $FallbackMessage
    ) -join [Environment]::NewLine
    try {
        Add-Type -AssemblyName System.Windows.Forms
        [System.Windows.Forms.MessageBox]::Show(
            $message,
            'GraphSieve — ошибка установки обновления',
            [System.Windows.Forms.MessageBoxButtons]::OK,
            [System.Windows.Forms.MessageBoxIcon]::Error
        ) | Out-Null
    } catch {
        Write-Host $message -ForegroundColor Red
    }
}

try {
    $resolvedRoot = Resolve-Path -LiteralPath $ProjectRoot -ErrorAction Stop
    $ProjectRoot = [System.IO.Path]::GetFullPath($resolvedRoot.Path).TrimEnd([char[]]@('\', '/'))
    if ([string]::IsNullOrWhiteSpace($ProjectRoot)) { throw 'Не удалось определить путь к проекту.' }
}
catch {
    Stop-WithMessage ("Не удалось открыть папку проекта: " + $_.Exception.Message)
}

# Remove launchers/helpers from older releases: the current root has only two BAT files.
$obsoleteFiles = @(
    'ОТКРЫТЬ_АДМИНКУ.bat',
    'УСТАНОВИТЬ_КОНТЕКСТНОЕ_МЕНЮ.bat',
    'УДАЛИТЬ_КОНТЕКСТНОЕ_МЕНЮ.bat',
    'run.py',
    'scripts\install-context-menu.ps1',
    'scripts\uninstall-context-menu.ps1',
    'desktop\windows\install-context-menu.reg',
    'desktop\windows\uninstall-context-menu.reg'
)
foreach ($relative in $obsoleteFiles) {
    $obsoletePath = Join-Path $ProjectRoot $relative
    if (Test-Path -LiteralPath $obsoletePath) {
        Remove-Item -LiteralPath $obsoletePath -Force -ErrorAction SilentlyContinue
    }
}

# Preserve the requested elevated workflow. Paths are quoted as one argument so spaces/Cyrillic work.
$currentIdentity = [Security.Principal.WindowsIdentity]::GetCurrent()
$currentPrincipal = New-Object Security.Principal.WindowsPrincipal($currentIdentity)
$isAdmin = $currentPrincipal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host 'Запрашиваю права администратора Windows (UAC)…' -ForegroundColor Yellow
    $scriptArg = '"{0}"' -f $PSCommandPath
    $rootArg = '"{0}"' -f $ProjectRoot
    $argumentLine = '-NoProfile -ExecutionPolicy Bypass -File {0} -ProjectRoot {1}' -f $scriptArg, $rootArg
    if ($InstallOnly) { $argumentLine += ' -InstallOnly' }
    Start-Process -FilePath 'powershell.exe' -Verb RunAs -WorkingDirectory $ProjectRoot -ArgumentList $argumentLine
    exit 0
}

$backend = Join-Path $ProjectRoot 'backend'
$frontend = Join-Path $ProjectRoot 'frontend'
$runtimeRoot = Join-Path $ProjectRoot '.runtime'
$toolsDir = Join-Path $runtimeRoot 'tools'
$downloadsDir = Join-Path $runtimeRoot 'downloads'
$pythonDir = Join-Path $runtimeRoot 'python'
$cacheDir = Join-Path $runtimeRoot 'uv-cache'
$serviceDir = Join-Path $runtimeRoot 'service'
$uvExe = Join-Path $toolsDir 'uv.exe'
$venv = Join-Path $backend '.venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'
$venvPythonw = Join-Path $venv 'Scripts\pythonw.exe'

New-Item -ItemType Directory -Force -Path $toolsDir, $downloadsDir, $pythonDir, $cacheDir, $serviceDir | Out-Null
$env:UV_PYTHON_INSTALL_DIR = $pythonDir
$env:UV_CACHE_DIR = $cacheDir
$env:UV_PYTHON_PREFERENCE = 'only-managed'
$env:UV_PYTHON_NO_REGISTRY = '1'
$env:UV_NO_PROGRESS = '0'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

Write-Host ''
Write-Host '============================================================' -ForegroundColor Cyan
Write-Host ' GraphSieve — WINDOWS INSTALL / BACKGROUND START' -ForegroundColor Cyan
Write-Host '============================================================' -ForegroundColor Cyan
Write-Host "Проект: $ProjectRoot"
Write-Host "Все локальные инструменты: $runtimeRoot" -ForegroundColor DarkGray
Write-Host ''

# Download uv locally. Its Python downloads, cache and venv all remain under this project.
if (-not (Test-Path -LiteralPath $uvExe)) {
    if (-not [Environment]::Is64BitOperatingSystem) { Stop-WithMessage 'Для GraphSieve требуется 64-разрядная Windows.' }
    $machineArch = $env:PROCESSOR_ARCHITECTURE
    if ($env:PROCESSOR_ARCHITEW6432) { $machineArch = $env:PROCESSOR_ARCHITEW6432 }
    $uvArchiveName = if ($machineArch -eq 'ARM64') { 'uv-aarch64-pc-windows-msvc.zip' } else { 'uv-x86_64-pc-windows-msvc.zip' }
    $uvZip = Join-Path $downloadsDir $uvArchiveName
    $extractDir = Join-Path $downloadsDir 'uv-extracted'
    $uvUrl = 'https://github.com/astral-sh/uv/releases/latest/download/{0}' -f $uvArchiveName
    try {
        if (Test-Path -LiteralPath $uvZip) { Remove-Item -LiteralPath $uvZip -Force }
        if (Test-Path -LiteralPath $extractDir) { Remove-Item -LiteralPath $extractDir -Recurse -Force }
        Write-Host 'Скачиваю uv в .runtime\tools…' -ForegroundColor Yellow
        Invoke-WebRequest -Uri $uvUrl -OutFile $uvZip -UseBasicParsing
        Expand-Archive -LiteralPath $uvZip -DestinationPath $extractDir -Force
        $downloadedUv = Get-ChildItem -LiteralPath $extractDir -Filter 'uv.exe' -File -Recurse | Select-Object -First 1
        if (-not $downloadedUv) { throw 'В архиве uv не найден uv.exe.' }
        Copy-Item -LiteralPath $downloadedUv.FullName -Destination $uvExe -Force
        Remove-Item -LiteralPath $extractDir -Recurse -Force
        Remove-Item -LiteralPath $uvZip -Force
    }
    catch { Stop-WithMessage ("Не удалось скачать uv. Проверь интернет/GitHub. " + $_.Exception.Message) }
}
if (-not (Test-Path -LiteralPath $uvExe)) { Stop-WithMessage "Не найден uv.exe: $uvExe" }

# Query Python metadata from a temporary script, avoiding PowerShell 5.1 native-argument quote stripping.
$pythonInfoScript = Join-Path $runtimeRoot 'python-info.py'
$pythonInfoSource = @'
import json
import sys
print(json.dumps({"version": f"{sys.version_info.major}.{sys.version_info.minor}", "base_prefix": sys.base_prefix}, ensure_ascii=True))
'@
Set-Content -LiteralPath $pythonInfoScript -Value $pythonInfoSource -Encoding ASCII
function Get-PythonRuntimeInfo {
    param([string]$Executable)
    try {
        $output = & $Executable $pythonInfoScript 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        $line = $output | Select-Object -Last 1
        if ([string]::IsNullOrWhiteSpace([string]$line)) { return $null }
        return ($line | ConvertFrom-Json -ErrorAction Stop)
    }
    catch { return $null }
}

$managedPython = $null
$pythonCandidates = Get-ChildItem -LiteralPath $pythonDir -Filter 'python.exe' -File -Recurse -ErrorAction SilentlyContinue
foreach ($candidate in $pythonCandidates) {
    $info = Get-PythonRuntimeInfo -Executable $candidate.FullName
    if ($info -and $info.version -eq '3.12') { $managedPython = $candidate.FullName; break }
}
if (-not $managedPython) {
    Write-Host 'Скачиваю CPython 3.12 внутрь .runtime\python…' -ForegroundColor Yellow
    & $uvExe python install 3.12
    if ($LASTEXITCODE -ne 0) { Stop-WithMessage 'Не удалось установить Python 3.12 в папку проекта.' }
    $pythonCandidates = Get-ChildItem -LiteralPath $pythonDir -Filter 'python.exe' -File -Recurse -ErrorAction SilentlyContinue
    foreach ($candidate in $pythonCandidates) {
        $info = Get-PythonRuntimeInfo -Executable $candidate.FullName
        if ($info -and $info.version -eq '3.12') { $managedPython = $candidate.FullName; break }
    }
}
if (-not $managedPython) { Stop-WithMessage "Python 3.12 не найден внутри $pythonDir" }
Write-Host "Python 3.12: $managedPython" -ForegroundColor Green

# Recreate only if the existing venv is broken or points outside this project's managed Python runtime.
$recreateVenv = $true
if (Test-Path -LiteralPath $venvPython) {
    $venvInfo = Get-PythonRuntimeInfo -Executable $venvPython
    if ($venvInfo -and $venvInfo.version -eq '3.12') {
        $base = [System.IO.Path]::GetFullPath([string]$venvInfo.base_prefix).TrimEnd([char[]]@('\', '/'))
        $managedRoot = [System.IO.Path]::GetFullPath($pythonDir).TrimEnd([char[]]@('\', '/'))
        if ($base.StartsWith($managedRoot, [StringComparison]::OrdinalIgnoreCase)) { $recreateVenv = $false }
    }
}
if ($recreateVenv) {
    if (Test-Path -LiteralPath $venv) { Remove-Item -LiteralPath $venv -Recurse -Force }
    Write-Host 'Создаю backend\.venv на локальном Python…' -ForegroundColor Yellow
    & $uvExe venv --python $managedPython $venv
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) { Stop-WithMessage 'Не удалось создать backend\.venv.' }
}

# The recovery helper restores package freezes through pip; make sure the venv has pip first.
& $venvPython -m ensurepip --upgrade
if ($LASTEXITCODE -ne 0) { Stop-WithMessage 'Не удалось подготовить pip для проверки/восстановления резервной копии.' }

$nodeCommand = Get-Command 'node.exe' -ErrorAction SilentlyContinue
$npmCommand = Get-Command 'npm.cmd' -ErrorAction SilentlyContinue
if (-not $nodeCommand -or -not $npmCommand) { Stop-WithMessage 'Не найден Node.js LTS. Установи Node.js с https://nodejs.org/ и снова запусти УСТАНОВИТЬ.bat.' }

# Frontend dependencies live in frontend/node_modules; npm cache remains inside .runtime.
$env:npm_config_cache = Join-Path $runtimeRoot 'npm-cache'
New-Item -ItemType Directory -Force -Path $env:npm_config_cache | Out-Null

# Recover an interrupted update/rollback before npm build or normal service startup.
# A live manager or handoff coordinator owns the transaction; never repair files while it runs.
$handoffScript = Join-Path $ProjectRoot 'scripts\update_handoff.py'
$managerPidFileForRecovery = Join-Path $serviceDir 'manager.pid'
$startupManagerAlive = $false
if (Test-Path -LiteralPath $managerPidFileForRecovery) {
    try {
        $startupManagerPid = [int](Get-Content -LiteralPath $managerPidFileForRecovery -Raw)
        $startupManagerProcess = Get-CimInstance -ClassName Win32_Process -Filter ("ProcessId = {0}" -f $startupManagerPid) -ErrorAction Stop
        $startupManagerCommand = [string]$startupManagerProcess.CommandLine
        if (-not [string]::IsNullOrWhiteSpace($startupManagerCommand) -and
            $startupManagerCommand.IndexOf((Join-Path $ProjectRoot 'service.py'), [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
            $startupManagerCommand -match '(?i)\bserve\b') {
            $startupManagerAlive = $true
        }
    }
    catch { $startupManagerAlive = $false }
}
$pendingHandoffs = @(
    (Join-Path $serviceDir 'update-handoff.json'),
    (Join-Path $serviceDir 'rollback-handoff.json'),
    (Join-Path $serviceDir 'update-transaction.json')
) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf }
if ($pendingHandoffs.Count -gt 0 -and $startupManagerAlive) {
    Write-Host 'GraphSieve уже выполняет обновление или откат. Не запускаю параллельное восстановление; открою работающую админку.' -ForegroundColor Yellow
    $pendingHandoffs = @()
}
if ($pendingHandoffs.Count -gt 0) {
    # If the manager died, stop the independent watchdog before touching files.
    $watchdogPidFileForRecovery = Join-Path $serviceDir 'watchdog.pid'
    if (Test-Path -LiteralPath $watchdogPidFileForRecovery) {
        try {
            $watchdogPidForRecovery = [int](Get-Content -LiteralPath $watchdogPidFileForRecovery -Raw)
            $watchdogProcessForRecovery = Get-CimInstance -ClassName Win32_Process -Filter ("ProcessId = {0}" -f $watchdogPidForRecovery) -ErrorAction SilentlyContinue
            if ($watchdogProcessForRecovery) {
                Set-Content -LiteralPath (Join-Path $serviceDir 'watchdog.stop') -Value 'boot recovery owns update transaction' -Encoding ASCII
                $watchdogDeadline = (Get-Date).AddSeconds(30)
                while ((Get-Date) -lt $watchdogDeadline) {
                    $stillRunning = Get-CimInstance -ClassName Win32_Process -Filter ("ProcessId = {0}" -f $watchdogPidForRecovery) -ErrorAction SilentlyContinue
                    if (-not $stillRunning) { break }
                    Start-Sleep -Seconds 1
                }
                $stillRunning = Get-CimInstance -ClassName Win32_Process -Filter ("ProcessId = {0}" -f $watchdogPidForRecovery) -ErrorAction SilentlyContinue
                if ($stillRunning) {
                    Show-UpdateRecoveryError -ProjectRoot $ProjectRoot -ServiceDir $serviceDir -FallbackMessage 'Watchdog ещё работает и может перезапустить старый supervisor. Восстановление файлов остановлено, чтобы не повредить библиотеку.'
                    Stop-WithMessage 'Не удалось безопасно остановить watchdog. Не удаляй .runtime; повтори запуск после завершения фонового процесса.'
                }
            }
        } catch {
            Show-UpdateRecoveryError -ProjectRoot $ProjectRoot -ServiceDir $serviceDir -FallbackMessage ('Не удалось проверить watchdog: ' + $_.Exception.Message)
            Stop-WithMessage 'Восстановление остановлено до проверки фоновых процессов.'
        }
    }

    Write-Host 'Обнаружена незавершённая операция обновления. Проверяю передачу управления…' -ForegroundColor Yellow
    $handoffDeadline = (Get-Date).AddSeconds(120)
    do {
        $activeHandoffs = @(
            Get-CimInstance -ClassName Win32_Process -ErrorAction SilentlyContinue |
                Where-Object {
                    $_.CommandLine -and
                    $_.CommandLine.IndexOf($handoffScript, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
                    $_.CommandLine -match '(?i)--handoff-file'
                }
        )
        if ($activeHandoffs.Count -eq 0) { break }
        if ((Get-Date) -ge $handoffDeadline) {
            Stop-WithMessage 'Процесс передачи обновления всё ещё работает. Не закрывай его принудительно; проверь .runtime\service\service.log и повтори запуск после завершения.'
        }
        Start-Sleep -Seconds 2
        $pendingHandoffs = @(
            (Join-Path $serviceDir 'update-handoff.json'),
            (Join-Path $serviceDir 'rollback-handoff.json'),
            (Join-Path $serviceDir 'update-transaction.json')
        ) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf }
        if ($pendingHandoffs.Count -eq 0) { break }
    } while ($true)

    $pendingHandoffs = @(
        (Join-Path $serviceDir 'update-handoff.json'),
        (Join-Path $serviceDir 'rollback-handoff.json'),
        (Join-Path $serviceDir 'update-transaction.json')
    ) | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf }
    if ($pendingHandoffs.Count -gt 0) {
        Write-Host 'Передача прервалась. Автоматически восстанавливаю сохранённую рабочую версию…' -ForegroundColor Yellow
        & $venvPython $handoffScript --project-root $ProjectRoot --service-dir $serviceDir --repair-snapshot
        if ($LASTEXITCODE -ne 0) {
            Show-UpdateRecoveryError -ProjectRoot $ProjectRoot -ServiceDir $serviceDir -FallbackMessage 'Автоматический откат не завершился. Резервная копия сохранена; восстановление нужно продолжить после проверки журналов.'
            Stop-WithMessage 'Не удалось автоматически восстановить прерванное обновление. Резервная копия сохранена; смотри .runtime\service\service.log. Не удаляй .runtime.'
        }
        Remove-Item -LiteralPath (Join-Path $serviceDir 'watchdog.stop') -Force -ErrorAction SilentlyContinue
        Write-Host 'Проверка восстановления завершена. Диагностика появится в GraphSieve после запуска.' -ForegroundColor Green
    }
}
$npmMarker = Join-Path $frontend 'node_modules\.rosh-package-installed.txt'
$packageJson = Join-Path $frontend 'package.json'
$needNpm = -not (Test-Path -LiteralPath $npmMarker) -or -not (Test-Path -LiteralPath (Join-Path $frontend 'node_modules\vite\bin\vite.js'))
if (-not $needNpm -and (Test-Path -LiteralPath $packageJson)) {
    $needNpm = (Get-Item -LiteralPath $packageJson).LastWriteTimeUtc -gt (Get-Item -LiteralPath $npmMarker).LastWriteTimeUtc
}

# A marker alone is not proof that every declared dependency exists. Older releases
# could leave a marker while a newly-added package (e.g. framer-motion) was missing.
if (-not $needNpm -and (Test-Path -LiteralPath $packageJson)) {
    try {
        $package = Get-Content -LiteralPath $packageJson -Raw | ConvertFrom-Json -ErrorAction Stop
        $declared = @()
        if ($package.dependencies) { $declared += $package.dependencies.PSObject.Properties.Name }
        if ($package.devDependencies) { $declared += $package.devDependencies.PSObject.Properties.Name }
        foreach ($dependency in $declared) {
            $dependencyPath = Join-Path (Join-Path $frontend 'node_modules') ($dependency -replace '/', '\')
            if (-not (Test-Path -LiteralPath $dependencyPath -PathType Container)) {
                Write-Host "Не найдена frontend-зависимость: $dependency. Переустанавливаю пакеты…" -ForegroundColor Yellow
                $needNpm = $true
                break
            }
        }
    }
    catch {
        Write-Host 'Не удалось проверить frontend-зависимости. Выполняю npm install заново…' -ForegroundColor Yellow
        $needNpm = $true
    }
}
if ($needNpm) {
    Write-Host 'Устанавливаю frontend-зависимости…' -ForegroundColor Yellow
    Push-Location $frontend
    try {
        & $npmCommand.Source install --include=dev --no-audit --no-fund
        if ($LASTEXITCODE -ne 0) { Stop-WithMessage 'npm install завершился с ошибкой. Проверь интернет, затем повтори УСТАНОВИТЬ.bat.' }
        # Verify the exact package which previously caused the reported build failure.
        if (-not (Test-Path -LiteralPath (Join-Path $frontend 'node_modules\framer-motion'))) {
            Stop-WithMessage 'После npm install пакет framer-motion всё ещё отсутствует. Проверь frontend/package.json и доступ к npm registry.'
        }
        New-Item -ItemType File -Path $npmMarker -Force | Out-Null
    }
    finally { Pop-Location }
}

# Always rebuild the production client on every normal launch. This keeps the UI
# synchronized with source edits without requiring the user to run УСТАНОВИТЬ.bat.
# InstallOnly also performs a build, so a freshly installed copy is immediately ready.
$buildMarker = Join-Path $runtimeRoot 'frontend-build.marker'
Write-Host 'Собираю production-админку перед запуском…' -ForegroundColor Yellow
Push-Location $frontend
try {
    & $npmCommand.Source run build
    if ($LASTEXITCODE -ne 0) { Stop-WithMessage 'Production-сборка React завершилась с ошибкой. Проверь TypeScript выше в логе.' }
    New-Item -ItemType File -Path $buildMarker -Force | Out-Null
}
finally { Pop-Location }

# Backend packages are installed only into this project's venv.
$requirements = Join-Path $backend 'requirements.txt'
$requirementsMarker = Join-Path $venv 'rosh-requirements-installed.txt'
$needPythonPackages = -not (Test-Path -LiteralPath $requirementsMarker)
if (-not $needPythonPackages -and (Test-Path -LiteralPath $requirements)) {
    $needPythonPackages = (Get-Item -LiteralPath $requirements).LastWriteTimeUtc -gt (Get-Item -LiteralPath $requirementsMarker).LastWriteTimeUtc
}
if ($needPythonPackages) {
    Write-Host 'Устанавливаю Python-зависимости в backend\.venv…' -ForegroundColor Yellow
    & $uvExe pip install --python $venvPython -r $requirements
    if ($LASTEXITCODE -ne 0) { Stop-WithMessage 'Не удалось установить Python-зависимости. Проверь интернет и свободное место.' }
    New-Item -ItemType File -Path $requirementsMarker -Force | Out-Null
}

# OpenCV 5 moved the legacy Haar CascadeClassifier out of the main wheel.
# PySceneDetect's [opencv] extra can install that newer wheel over our pinned
# headless OpenCV 4 dependency. Repair the venv before starting the backend.
$opencvCheckScript = Join-Path $runtimeRoot 'opencv-env-check.py'
$opencvCheckSource = @'
import sys
import cv2

classifier = getattr(cv2, "CascadeClassifier", None)
data = getattr(cv2, "data", None)
haar_dir = getattr(data, "haarcascades", None)
if not callable(classifier) or not haar_dir:
    print(f"Incompatible OpenCV {getattr(cv2, '__version__', 'unknown')}: Haar CascadeClassifier is unavailable.")
    sys.exit(3)
print(f"OpenCV face detection API OK: {cv2.__version__}")
'@
Set-Content -LiteralPath $opencvCheckScript -Value $opencvCheckSource -Encoding ASCII
try { & $venvPython $opencvCheckScript; $opencvCheckCode = $LASTEXITCODE }
finally { Remove-Item -LiteralPath $opencvCheckScript -Force -ErrorAction SilentlyContinue }
if ($opencvCheckCode -ne 0) {
    Write-Host 'Обнаружена несовместимая сборка OpenCV. Восстанавливаю закреплённый OpenCV 4.10…' -ForegroundColor Yellow
    & $uvExe pip uninstall --python $venvPython -y opencv-python opencv-contrib-python opencv-contrib-python-headless opencv-python-headless
    if ($LASTEXITCODE -ne 0) { Stop-WithMessage 'Не удалось удалить конфликтующие OpenCV-пакеты из backend\.venv.' }
    & $uvExe pip install --python $venvPython opencv-python-headless==4.10.0.84
    if ($LASTEXITCODE -ne 0) { Stop-WithMessage 'Не удалось восстановить opencv-python-headless 4.10.0.84.' }
    Set-Content -LiteralPath $opencvCheckScript -Value $opencvCheckSource -Encoding ASCII
    try { & $venvPython $opencvCheckScript; $opencvCheckCode = $LASTEXITCODE }
    finally { Remove-Item -LiteralPath $opencvCheckScript -Force -ErrorAction SilentlyContinue }
    if ($opencvCheckCode -ne 0) { Stop-WithMessage 'OpenCV по-прежнему несовместим после восстановления. Проверь backend\.venv и журнал установки.' }
    Write-Host 'OpenCV восстановлен; обнаружение лиц доступно.' -ForegroundColor Green
}

$pythonCheckScript = Join-Path $runtimeRoot 'python-env-check.py'
$pythonCheckSource = @'
import sys
import fastapi
import uvicorn
print("RoSH venv OK: " + sys.version.split()[0])
'@
Set-Content -LiteralPath $pythonCheckScript -Value $pythonCheckSource -Encoding ASCII
try { & $venvPython $pythonCheckScript; $checkCode = $LASTEXITCODE }
finally { Remove-Item -LiteralPath $pythonCheckScript -Force -ErrorAction SilentlyContinue }
if ($checkCode -ne 0) { Stop-WithMessage 'Проверка Python virtualenv не пройдена.' }

if (-not (Test-Path -LiteralPath (Join-Path $backend '.env'))) {
    Copy-Item -LiteralPath (Join-Path $backend '.env.example') -Destination (Join-Path $backend '.env')
}
New-Item -ItemType Directory -Force -Path (Join-Path $backend 'data') | Out-Null
New-Item -ItemType Directory -Force -Path $serviceDir | Out-Null

if ($InstallOnly) {
    Write-Host ''
    Write-Host 'Установка GraphSieve завершена.' -ForegroundColor Green
    Write-Host "Python runtime: $pythonDir" -ForegroundColor Green
    Write-Host "Virtualenv:     $venv" -ForegroundColor Green
    Write-Host 'Теперь запусти ЗАПУСТИТЬ.bat. Отдельный файл для открытия админки не нужен.' -ForegroundColor Cyan
    Read-Host 'Нажми Enter для закрытия' | Out-Null
    exit 0
}

# Start the supervisor as a detached, windowless pythonw process.
$env:PYTHONUTF8 = '1'
$env:ROSH_PROJECT_ROOT = $ProjectRoot
$env:ROSH_SERVICE_DIR = $serviceDir
$env:ROSH_NODE_EXE = $nodeCommand.Source
$env:ROSH_NPM_EXE = $npmCommand.Source
$serviceScript = Join-Path $ProjectRoot 'service.py'
if (-not (Test-Path -LiteralPath $serviceScript)) { Stop-WithMessage "Не найден supervisor: $serviceScript" }

function Test-HttpReady {
    param([string]$Url)
    try {
        $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2
        return ($response.StatusCode -eq 200)
    }
    catch { return $false }
}

$managerPidFile = Join-Path $serviceDir 'manager.pid'
$managerAlive = $false
if (Test-Path -LiteralPath $managerPidFile) {
    try {
        $managerPid = [int](Get-Content -LiteralPath $managerPidFile -Raw)
        $managerProcess = Get-CimInstance -ClassName Win32_Process -Filter ("ProcessId = {0}" -f $managerPid) -ErrorAction Stop
        $managerCommand = [string]$managerProcess.CommandLine
        $expectedManagerScript = Join-Path $ProjectRoot 'service.py'
        if (-not [string]::IsNullOrWhiteSpace($managerCommand) -and
            $managerCommand.IndexOf($expectedManagerScript, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
            $managerCommand -match '(?i)\bserve\b') {
            $managerAlive = $true
        }
    }
    catch { $managerAlive = $false }
}
$networkFile = Join-Path $serviceDir 'network.json'
$networkConfig = @{ client_port = 5173; api_port = 8000; lan_enabled = $false }
if (Test-Path -LiteralPath $networkFile) {
    try {
        $loadedNetwork = Get-Content -LiteralPath $networkFile -Raw | ConvertFrom-Json
        if ($loadedNetwork.client_port) { $networkConfig.client_port = [int]$loadedNetwork.client_port }
        if ($loadedNetwork.api_port) { $networkConfig.api_port = [int]$loadedNetwork.api_port }
        if ($null -ne $loadedNetwork.lan_enabled) { $networkConfig.lan_enabled = [bool]$loadedNetwork.lan_enabled }
    } catch { Stop-WithMessage ("Файл сетевых настроек повреждён: " + $_.Exception.Message) }
}
$clientPort = [int]$networkConfig.client_port
$apiPort = [int]$networkConfig.api_port
$apiReady = Test-HttpReady ("http://127.0.0.1:{0}/api/auth/status" -f $apiPort)
$uiReady = Test-HttpReady ("http://127.0.0.1:{0}/" -f $clientPort)
if (-not $managerAlive) {
    if (Test-Path -LiteralPath $managerPidFile) { Remove-Item -LiteralPath $managerPidFile -Force -ErrorAction SilentlyContinue }
    if ($apiReady -or $uiReady) {
        Stop-WithMessage ("Порты {0} или {1} уже заняты другой/старой копией GraphSieve. Закрой старую копию и повтори запуск." -f $apiPort, $clientPort)
    }
    if (-not (Test-Path -LiteralPath $venvPythonw)) { $venvPythonw = $venvPython }
    $startArgs = '"{0}" serve' -f $serviceScript
    Write-Host 'Запускаю GraphSieve в фоновом режиме…' -ForegroundColor Yellow
    try {
        Start-Process -FilePath $venvPythonw -ArgumentList $startArgs -WorkingDirectory $ProjectRoot -WindowStyle Hidden | Out-Null
    }
    catch { Stop-WithMessage ("Не удалось запустить фоновый диспетчер: " + $_.Exception.Message) }
}

Write-Host 'Ожидаю запуск backend и React frontend…' -ForegroundColor Yellow
$ready = $false
for ($i = 0; $i -lt 75; $i++) {
    if ((Test-HttpReady ("http://127.0.0.1:{0}/api/auth/status" -f $apiPort)) -and (Test-HttpReady ("http://127.0.0.1:{0}/" -f $clientPort))) {
        $ready = $true
        break
    }
    if ((Test-Path -LiteralPath $managerPidFile) -and $i -gt 3) {
        try {
            $activeManagerPid = [int](Get-Content -LiteralPath $managerPidFile -Raw)
            Get-Process -Id $activeManagerPid -ErrorAction Stop | Out-Null
        }
        catch { break }
    }
    Start-Sleep -Seconds 1
}
if (-not $ready) {
    $log = Join-Path $serviceDir 'service.log'
    $backendLog = Join-Path $serviceDir 'backend.log'
    Write-Host 'Фоновая служба не ответила за 75 секунд. Последние строки логов:' -ForegroundColor Red
    foreach ($file in @($log,$backendLog,(Join-Path $serviceDir 'frontend.log'))) {
        if (Test-Path -LiteralPath $file) {
            Write-Host "--- $file" -ForegroundColor DarkGray
            Get-Content -LiteralPath $file -Tail 18 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host $_ }
        }
    }
    Stop-WithMessage 'Не удалось запустить GraphSieve. Проверь логи в .runtime\service.'
}

Write-Host ''
Write-Host 'GraphSieve запущена в фоне.' -ForegroundColor Green
Write-Host ("Админка: http://127.0.0.1:{0}" -f $clientPort) -ForegroundColor Cyan
Write-Host 'Логи:    .runtime\service\' -ForegroundColor DarkGray
Write-Host 'Остановка и контекстное меню управляются из веб-админки → Настройки.' -ForegroundColor Yellow
try { Start-Process ("http://127.0.0.1:{0}" -f $clientPort) | Out-Null } catch { }
Start-Sleep -Seconds 2
exit 0

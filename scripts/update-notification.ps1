param(
    [string]$Version = 'новая версия',
    [string]$Status = 'completed',
    [string]$Message = '',
    [string]$ProjectRoot = '',
    [string]$LogPath = '',
    [string]$PreferencesPath = '',
    [switch]$NoBootstrap
)

$ErrorActionPreference = 'Stop'
$Aumid = 'RoSH.GraphSieve.Desktop'
if ([string]::IsNullOrWhiteSpace($ProjectRoot)) {
    $ProjectRoot = Split-Path -Parent $PSScriptRoot
}
$ProjectRoot = [System.IO.Path]::GetFullPath($ProjectRoot)
if ([string]::IsNullOrWhiteSpace($LogPath)) {
    $LogPath = Join-Path $ProjectRoot '.runtime\service\notification.log'
}
if ([string]::IsNullOrWhiteSpace($PreferencesPath)) {
    $PreferencesPath = Join-Path $ProjectRoot 'backend\data\system_notifications.json'
}

function Write-NotificationLog {
    param([string]$Message)
    try {
        $directory = Split-Path -Parent $LogPath
        if (-not (Test-Path -LiteralPath $directory)) {
            New-Item -ItemType Directory -Force -Path $directory | Out-Null
        }
        $line = '[{0}] {1}{2}' -f [DateTime]::UtcNow.ToString('o'), $Message, [Environment]::NewLine
        [System.IO.File]::AppendAllText($LogPath, $line, [System.Text.Encoding]::UTF8)
    } catch { }
}

function Test-GraphSieveNotificationsEnabled {
    if (-not (Test-Path -LiteralPath $PreferencesPath -PathType Leaf)) {
        return $false
    }
    try {
        $preferences = Get-Content -LiteralPath $PreferencesPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($null -ne $preferences.enabled) {
            return [bool]$preferences.enabled
        }
        # Compatibility with notification preferences written before the global switch.
        if ($null -ne $preferences.analysis_complete) {
            return [bool]$preferences.analysis_complete
        }
        return $false
    } catch {
        Write-NotificationLog ("Windows notification preference could not be read: " + $_.Exception.Message)
        return $false
    }
}

function Register-GraphSieveToastIdentity {
    $startMenu = Join-Path ([Environment]::GetFolderPath('StartMenu')) 'Programs'
    $appFolder = Join-Path $startMenu 'GraphSieve'
    New-Item -ItemType Directory -Force -Path $appFolder | Out-Null
    $shortcutPath = Join-Path $appFolder 'GraphSieve.lnk'
    $launcher = Join-Path $ProjectRoot 'scripts\start-admin.ps1'
    if (-not (Test-Path -LiteralPath $launcher)) {
        throw "Не найден launcher: $launcher"
    }

    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $shortcut.Arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}" -ProjectRoot "{1}"' -f $launcher, $ProjectRoot
    $shortcut.WorkingDirectory = $ProjectRoot
    $shortcut.Description = 'GraphSieve — локальная медиатека'
    $shortcut.IconLocation = (Join-Path $env:SystemRoot 'System32\shell32.dll') + ', 44'
    $shortcut.Save()

    $registryPath = 'HKCU:\Software\Classes\AppUserModelId\' + $Aumid
    New-Item -Path $registryPath -Force | Out-Null
    New-ItemProperty -Path $registryPath -Name 'DisplayName' -Value 'GraphSieve' -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $registryPath -Name 'ShowInSettings' -Value 1 -PropertyType DWord -Force | Out-Null

    if (-not ('RoSH.ToastInterop.IPropertyStore' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

namespace RoSH.ToastInterop {
    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    public struct PROPERTYKEY {
        public Guid fmtid;
        public uint pid;
    }

    [StructLayout(LayoutKind.Explicit, Size = 16)]
    public struct PROPVARIANT {
        [FieldOffset(0)] public ushort vt;
        [FieldOffset(8)] public IntPtr pwszVal;
    }

    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IPropertyStore {
        [PreserveSig] int GetCount(out uint cProps);
        [PreserveSig] int GetAt(uint iProp, out PROPERTYKEY pkey);
        [PreserveSig] int GetValue(ref PROPERTYKEY key, out PROPVARIANT pv);
        [PreserveSig] int SetValue(ref PROPERTYKEY key, ref PROPVARIANT pv);
        [PreserveSig] int Commit();
    }
}
'@
    }

    $shellLinkType = [Type]::GetTypeFromCLSID([Guid]'00021401-0000-0000-C000-000000000046')
    $shellLink = [Activator]::CreateInstance($shellLinkType)
    $persistFile = [System.Runtime.InteropServices.ComTypes.IPersistFile]$shellLink
    $persistFile.Load($shortcutPath, 0)
    $propertyStore = [RoSH.ToastInterop.IPropertyStore]$shellLink
    $key = New-Object RoSH.ToastInterop.PROPERTYKEY
    $key.fmtid = [Guid]'9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3'
    $key.pid = 5 # PKEY_AppUserModel_ID
    $variant = New-Object RoSH.ToastInterop.PROPVARIANT
    $variant.vt = 31 # VT_LPWSTR
    $variant.pwszVal = [Runtime.InteropServices.Marshal]::StringToCoTaskMemUni($Aumid)
    try {
        $hr = $propertyStore.SetValue([ref]$key, [ref]$variant)
        if ($hr -lt 0) { throw ('Could not set shortcut AppUserModelID (HRESULT 0x{0:X8})' -f $hr) }
        $hr = $propertyStore.Commit()
        if ($hr -lt 0) { throw ('Could not commit shortcut AppUserModelID (HRESULT 0x{0:X8})' -f $hr) }
    }
    finally {
        if ($variant.pwszVal -ne [IntPtr]::Zero) {
            [Runtime.InteropServices.Marshal]::FreeCoTaskMem($variant.pwszVal)
        }
        [Runtime.InteropServices.Marshal]::ReleaseComObject($shellLink) | Out-Null
    }
}

function Start-LegacySupervisorBootstrap {
    $serviceDir = Join-Path $ProjectRoot '.runtime\service'
    $pidFile = Join-Path $serviceDir 'manager.pid'
    $stopFile = Join-Path $serviceDir 'stop.request'
    $python = Join-Path $ProjectRoot 'backend\.venv\Scripts\python.exe'
    $helper = Join-Path $ProjectRoot 'scripts\update_handoff.py'

    if (-not (Test-Path -LiteralPath $pidFile)) {
        Write-NotificationLog 'Legacy bootstrap skipped: manager.pid is missing.'
        return $false
    }
    if (-not (Test-Path -LiteralPath $python) -or -not (Test-Path -LiteralPath $helper)) {
        Write-NotificationLog 'Legacy bootstrap skipped: updated Python runtime or handoff helper is missing.'
        return $false
    }
    if (Test-Path -LiteralPath $stopFile) {
        Write-NotificationLog 'Legacy bootstrap skipped: a stop request already exists.'
        return $false
    }

    $managerPid = 0
    if (-not [int]::TryParse(([System.IO.File]::ReadAllText($pidFile)).Trim(), [ref]$managerPid) -or $managerPid -le 0) {
        throw 'manager.pid contains an invalid process ID.'
    }

    [System.IO.File]::WriteAllText($stopFile, 'legacy updater bootstrap', [System.Text.Encoding]::ASCII)
    Write-NotificationLog "Legacy updater handoff requested for manager PID $managerPid."
    $pythonw = Join-Path $ProjectRoot 'backend\.venv\Scripts\pythonw.exe'
    if (Test-Path -LiteralPath $pythonw) {
        & $pythonw $helper --legacy-bootstrap --project-root $ProjectRoot --service-dir $serviceDir --old-manager-pid $managerPid
        $bootstrapExitCode = $LASTEXITCODE
    } else {
        $argumentLine = '--legacy-bootstrap --project-root "{0}" --service-dir "{1}" --old-manager-pid {2}' -f $ProjectRoot, $serviceDir, $managerPid
        $bootstrapProcess = Start-Process -FilePath $python -ArgumentList $argumentLine -WindowStyle Hidden -Wait -PassThru
        $bootstrapExitCode = $bootstrapProcess.ExitCode
    }
    if ($bootstrapExitCode -ne 0) {
        throw "Legacy supervisor bootstrap failed with exit code $bootstrapExitCode."
    }
    Write-NotificationLog 'Legacy updater bootstrap completed; new supervisor is healthy.'
    return $true
}

function Show-GraphSieveToast {
    param([string]$ToastStatus, [string]$ToastVersion, [string]$ToastMessage)
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
    $null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
    $safeVersion = [System.Security.SecurityElement]::Escape($ToastVersion)
    $safeMessage = [System.Security.SecurityElement]::Escape($ToastMessage)
    $title = switch ($ToastStatus) {
        'completed' { 'Обновление успешно установлено' }
        'rolled_back' { 'Обновление не удалось — версия восстановлена' }
        'restored' { 'Рабочая версия GraphSieve восстановлена' }
        default { 'Ошибка обновления GraphSieve' }
    }
    $safeTitle = [System.Security.SecurityElement]::Escape($title)
    $xmlText = @'
<toast>
  <visual>
    <binding template="ToastGeneric">
      <text>TITLE_PLACEHOLDER</text>
      <text>GraphSieve · версия VERSION_PLACEHOLDER</text>
      <text>MESSAGE_PLACEHOLDER</text>
    </binding>
  </visual>
</toast>
'@
    $xmlText = $xmlText.Replace('TITLE_PLACEHOLDER', $safeTitle)
    $xmlText = $xmlText.Replace('VERSION_PLACEHOLDER', $safeVersion)
    $xmlText = $xmlText.Replace('MESSAGE_PLACEHOLDER', $safeMessage)
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml($xmlText)
    $notification = [Windows.UI.Notifications.ToastNotification]::new($xml)
    $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($Aumid)
    $notifier.Show($notification)
}

$identityReady = $false
try {
    Register-GraphSieveToastIdentity
    $identityReady = $true
    Write-NotificationLog "GraphSieve toast identity registered (AUMID=$Aumid)."
} catch {
    Write-NotificationLog ("Windows toast identity registration failed: " + $_.Exception.ToString())
}

# Compatibility bridge: releases before 0.13.15 call this script with only -Version.
# They cannot restart their already-loaded service.py, so this script requests a clean
# stop and lets the freshly installed helper launch the new supervisor from disk.
$bootstrapSucceeded = [bool]$NoBootstrap
if (-not $NoBootstrap) {
    try {
        $bootstrapSucceeded = [bool](Start-LegacySupervisorBootstrap)
    } catch {
        $bootstrapSucceeded = $false
        Write-NotificationLog ("Legacy supervisor bootstrap failed: " + $_.Exception.ToString())
    }
}

if ($identityReady -and $bootstrapSucceeded) {
    if (-not (Test-GraphSieveNotificationsEnabled)) {
        Write-NotificationLog 'Toast suppressed because global Windows notifications are disabled.'
        exit 0
    }
    try {
        $message = $Message
        if ([string]::IsNullOrWhiteSpace($message)) {
            $message = switch ($Status) {
                'completed' { 'Приложение снова запущено и готово к работе.' }
                'rolled_back' { 'Предыдущая рабочая версия восстановлена.' }
                'restored' { 'Рабочая версия восстановлена.' }
                default { 'Проверь журнал обновления в .runtime\\service\\.' }
            }
        }
        Show-GraphSieveToast -ToastStatus $Status -ToastVersion $Version -ToastMessage $message
        Write-NotificationLog "Native Windows toast submitted successfully for version $Version (AUMID=$Aumid)."
        exit 0
    } catch {
        Write-NotificationLog ("Windows toast failed: " + $_.Exception.ToString())
        exit 1
    }
}
if (-not $bootstrapSucceeded) {
    Write-NotificationLog 'Toast suppressed because the legacy supervisor bootstrap did not complete.'
}
exit 1

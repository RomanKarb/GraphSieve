param(
    [string]$Version = 'новая версия',
    [Parameter(Mandatory = $true)][string]$ProjectRoot,
    [Parameter(Mandatory = $true)][string]$LogPath
)

$ErrorActionPreference = 'Stop'
$Aumid = 'RoSH.GraphSieve.Desktop'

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

try {
    $ProjectRoot = [System.IO.Path]::GetFullPath($ProjectRoot)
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

    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
    $null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
    $safeVersion = [System.Security.SecurityElement]::Escape($Version)
    $xmlText = @'
<toast>
  <visual>
    <binding template="ToastGeneric">
      <text>GraphSieve — обновление завершено</text>
      <text>Установлена версия VERSION_PLACEHOLDER.</text>
      <text>Приложение успешно перезапущено. Можно обновить страницу в браузере.</text>
    </binding>
  </visual>
</toast>
'@
    $xmlText = $xmlText.Replace('VERSION_PLACEHOLDER', $safeVersion)
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml($xmlText)
    $notification = [Windows.UI.Notifications.ToastNotification]::new($xml)
    $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($Aumid)
    $notifier.Show($notification)
    Write-NotificationLog "Native Windows toast submitted successfully for version $Version (AUMID=$Aumid)."
    exit 0
}
catch {
    Write-NotificationLog ("Windows toast failed: " + $_.Exception.ToString())
    exit 1
}

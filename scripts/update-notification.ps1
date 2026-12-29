param(
    [string]$Version = 'новая версия'
)

$ErrorActionPreference = 'Stop'
try {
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
      <text>Можно обновить страницу в браузере.</text>
    </binding>
  </visual>
</toast>
'@
    $xmlText = $xmlText.Replace('VERSION_PLACEHOLDER', $safeVersion)
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml($xmlText)
    $notification = [Windows.UI.Notifications.ToastNotification]::new($xml)
    # Use a registered Windows AUMID; notification failure must not affect the app.
    $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Microsoft.Windows.Explorer')
    $notifier.Show($notification)
}
catch { exit 0 }

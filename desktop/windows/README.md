# Windows Explorer integration

The Explorer context-menu integration is managed from the RoSH Memory web admin:

1. Open **Settings**.
2. In **Контекстное меню Windows**, click **Добавить** or **Удалить**.

The app registers/removes only its own per-user registry keys under `HKCU\Software\Classes`. No separate BAT, REG or PowerShell file is required. The menu can add folders, selected images/videos, or the current folder background to RoSH Memory.

# Windows Explorer integration

The Explorer context-menu integration is managed from the GraphSieve web admin:

1. Open **Settings**.
2. In **Контекстное меню Windows**, click **Добавить** or **Удалить**.

The app registers/removes only its own per-user registry keys under `HKCU\Software\Classes`. No separate BAT, REG or PowerShell file is required. The menu can add folders and selected image, camera RAW, video, or audio files to GraphSieve, as well as the current folder from its background menu.


The Explorer command passes its service directory explicitly, logs each invocation to `.runtime/service/explorer-bridge.log`, and accepts quoted paths containing spaces or non-ASCII characters. If Windows does not expand the selected path, the log records the raw arguments for diagnosis.
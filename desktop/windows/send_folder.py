# SPDX-License-Identifier: GPL-3.0-only
"""Windows Explorer bridge. Uses a per-install local secret, never a browser session token."""
import ctypes, json, os, sys, urllib.error, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVICE = ROOT / '.runtime' / 'service'
API_DEFAULT = 8000

def notify(title, message, error=False):
    try: ctypes.windll.user32.MessageBoxW(None, message, title, 0x10 if error else 0x40)
    except Exception: print(title + ': ' + message)

def api_base():
    config = SERVICE / 'network.json'
    try:
        data = json.loads(config.read_text(encoding='utf-8'))
        port = int(data.get('api_port') or API_DEFAULT)
        host = '127.0.0.1'
        return f'http://{host}:{port}/api'
    except Exception:
        return f'http://127.0.0.1:{API_DEFAULT}/api'

def main():
    paths = [arg.strip().strip('"') for arg in sys.argv[1:] if arg.strip()]
    if not paths:
        notify('RoSH Memory', 'Проводник не передал выбранный путь. Выбери папку, фото или видео и повтори.', True); return 2
    key_file = SERVICE / 'context-menu.key'
    try: secret = key_file.read_text(encoding='ascii').strip()
    except OSError:
        notify('RoSH Memory', 'Ключ интеграции не найден. Открой Настройки → Контекстное меню Windows и включи интеграцию заново.', True); return 2
    request = urllib.request.Request(api_base() + '/system/context-import', data=json.dumps({'paths': paths}, ensure_ascii=False).encode('utf-8'), headers={'Content-Type':'application/json; charset=utf-8','X-RoSH-Context-Key':secret}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=60) as response: result = json.loads(response.read().decode('utf-8'))
        catalogs = result.get('catalogs', []); files = result.get('files', []); errors = result.get('errors', [])
        lines = [f'Добавлено каталогов: {len(catalogs)}', f'Добавлено отдельных файлов: {len(files)}']
        if errors: lines.append('Не добавлено: ' + str(len(errors)) + '\n' + '\n'.join(f"{x.get('path')}: {x.get('error')}" for x in errors[:5]))
        notify('RoSH Memory', '\n'.join(lines) + '\n\nОткрой библиотеку — изменения появятся автоматически.')
        return 0
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode('utf-8', 'replace')[:1200]
        try: detail = json.loads(detail).get('detail', detail)
        except Exception: pass
        notify('RoSH Memory', f'Сервер отклонил запрос ({exc.code}):\n{detail}', True); return 1
    except Exception as exc:
        notify('RoSH Memory', 'Не удалось подключиться к RoSH Memory. Проверь, что сервер запущен.\n\n' + str(exc), True); return 1

if __name__ == '__main__': raise SystemExit(main())

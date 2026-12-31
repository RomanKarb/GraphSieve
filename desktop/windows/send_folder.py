# SPDX-License-Identifier: GPL-3.0-only
"""Windows Explorer bridge for GraphSieve.

Explorer expands %1/%V in the registered command. Arguments are intentionally
kept as separate argv items; never split a Windows path on spaces.
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVICE = Path(os.environ.get("ROSH_SERVICE_DIR") or (ROOT / ".runtime" / "service")).expanduser().resolve()
API_DEFAULT = 8000
APP_TITLE = "GraphSieve"


def _append_log(message: str) -> None:
    try:
        SERVICE.mkdir(parents=True, exist_ok=True)
        with (SERVICE / "explorer-bridge.log").open("a", encoding="utf-8") as stream:
            stream.write(message.rstrip() + "\n")
    except OSError:
        pass


def notify(title: str, message: str, error: bool = False) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(None, message, title, 0x10 if error else 0x40)
    except Exception:
        print(title + ": " + message)


def api_base() -> str:
    config = SERVICE / "network.json"
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
        port = int(data.get("api_port") or API_DEFAULT)
        if not 1024 <= port <= 65535:
            raise ValueError("invalid API port")
    except Exception:
        port = API_DEFAULT
    return f"http://127.0.0.1:{port}/api"


def parse_explorer_paths(arguments: list[str] | tuple[str, ...]) -> list[str]:
    """Normalize arguments from Explorer verbs without damaging spaces/Unicode."""
    paths: list[str] = []
    expect_value = False
    seen: set[str] = set()
    for raw in arguments:
        value = str(raw or "").strip()
        if expect_value:
            expect_value = False
            # Empty "%V" can be emitted for a background verb; do not let
            # the next switch or unrelated argument become its replacement.
            if not value:
                continue
        elif not value:
            continue
        elif value.casefold() in {"--path", "--folder", "--selection", "--explorer-path", "--service-dir"}:
            expect_value = True
            continue
        elif value.startswith("--path=") or value.startswith("--folder="):
            value = value.split("=", 1)[1].strip()
        elif value.startswith("--paths-json="):
            encoded = value.split("=", 1)[1]
            try:
                nested = json.loads(encoded)
            except (TypeError, ValueError):
                continue
            if isinstance(nested, list):
                for item in nested:
                    if isinstance(item, str):
                        nested_path = item.strip().strip('"')
                        if nested_path and nested_path.casefold() not in {"%1", "%v", "%l", "%*"}:
                            key = os.path.normcase(os.path.normpath(nested_path))
                            if key not in seen:
                                seen.add(key)
                                paths.append(nested_path)
            continue
        # Ignore shell placeholders that were not expanded. Do not treat
        # switches or debug flags as paths.
        value = value.strip().strip('"')
        if not value or value.startswith("--") or value.casefold() in {"%1", "%v", "%l", "%*", "%w"}:
            continue
        key = os.path.normcase(os.path.normpath(value))
        if key not in seen:
            seen.add(key)
            paths.append(value)
    return paths[:500]


def main(argv: list[str] | None = None) -> int:
    global SERVICE
    raw_arguments = list(sys.argv[1:] if argv is None else argv)
    for index, value in enumerate(raw_arguments[:-1]):
        if str(value).strip().casefold() == "--service-dir":
            SERVICE = Path(str(raw_arguments[index + 1]).strip().strip('"')).expanduser().resolve()
            break
    paths = parse_explorer_paths(raw_arguments)
    _append_log(
        "invoke pid={} cwd={!r} argv={!r} normalized_paths={}".format(
            os.getpid(), os.getcwd(), raw_arguments[:80], len(paths)
        )
    )
    if not paths:
        _append_log("ERROR: Explorer invocation contained no expanded path argument.")
        notify(
            APP_TITLE,
            "Windows не передала путь обработчику GraphSieve. "
            "Переустанови интеграцию в Настройки → Сервер и обслуживание, "
            "затем попробуй команду «Добавить в GraphSieve» в меню файла или папки.",
            True,
        )
        return 2

    key_file = SERVICE / "context-menu.key"
    try:
        secret = key_file.read_text(encoding="ascii").strip()
    except OSError:
        _append_log(f"ERROR: integration key missing at {key_file}")
        notify(
            APP_TITLE,
            "Ключ интеграции не найден. Открой Настройки → Сервер и обслуживание "
            "и переустанови интеграцию с Проводником.",
            True,
        )
        return 2
    if not secret:
        _append_log("ERROR: integration key is empty.")
        notify(APP_TITLE, "Ключ интеграции пустой. Переустанови интеграцию с Проводником.", True)
        return 2

    payload = json.dumps({"paths": paths}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        api_base() + "/system/context-import",
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-GraphSieve-Context-Key": secret,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            result = json.loads(response.read().decode("utf-8"))
        catalogs = result.get("catalogs", [])
        files = result.get("files", [])
        errors = result.get("errors", [])
        skipped = int(result.get("skipped", 0) or 0)
        lines = [
            f"Добавлено каталогов: {len(catalogs)}",
            f"Добавлено файлов: {len(files)}",
        ]
        if skipped:
            lines.append(f"Уже в библиотеке: {skipped}")
        if errors:
            lines.append(
                "Не добавлено: {}\n{}".format(
                    len(errors),
                    "\n".join(
                        f"{item.get('path')}: {item.get('error')}" for item in errors[:6]
                    ),
                )
            )
        if not catalogs and not files and not errors and not skipped:
            lines.append("Сервер не обнаружил новых материалов.")
        _append_log(
            "SUCCESS: paths={} catalogs={} files={} skipped={} errors={}".format(
                len(paths), len(catalogs), len(files), skipped, len(errors)
            )
        )
        notify(APP_TITLE, "\n".join(lines) + "\n\nМатериалы добавлены в библиотеку GraphSieve.")
        return 0 if not errors else 1
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:1200]
        try:
            detail = json.loads(detail).get("detail", detail)
        except Exception:
            pass
        _append_log(f"HTTP ERROR {exc.code}: {detail}")
        notify(APP_TITLE, f"Сервер GraphSieve отклонил запрос ({exc.code}):\n{detail}", True)
        return 1
    except Exception as exc:
        _append_log(f"CONNECTION ERROR: {exc!r}")
        notify(
            APP_TITLE,
            "Не удалось подключиться к GraphSieve. Проверь, что служба запущена.\n\n"
            + str(exc),
            True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

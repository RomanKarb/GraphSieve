import json
import os
import re

def update_file(filepath, version, notes, credits_html):
    if not os.path.exists(filepath):
        return
    with open(filepath, "r", encoding="utf-8") as f:
        text = f.read()

    if version:
        text = re.sub(
            r"<!-- VERSION:START -->.*?<!-- VERSION:END -->",
            f"<!-- VERSION:START -->**v{version}**<!-- VERSION:END -->",
            text,
            flags=re.DOTALL,
        )

    if notes:
        text = re.sub(
            r"<!-- RELEASE_NOTES:START -->.*?<!-- RELEASE_NOTES:END -->",
            f"<!-- RELEASE_NOTES:START -->\n{notes}\n<!-- RELEASE_NOTES:END -->",
            text,
            flags=re.DOTALL,
        )

    if credits_html is not None:
        text = re.sub(
            r"<!-- CREDITS:START -->.*?<!-- CREDITS:END -->",
            f"<!-- CREDITS:START -->\n{credits_html}\n<!-- CREDITS:END -->",
            text,
            flags=re.DOTALL,
        )

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(text)

# 1. Читаем version.json
version, release_notes = None, None
if os.path.exists("version.json"):
    with open("version.json", "r", encoding="utf-8") as f:
        v_data = json.load(f)
    version = v_data.get("version")
    release_notes = v_data.get("release_notes")

# 2. Читаем credits.json и собираем сетку
credits_html = None
if os.path.exists("credits.json"):
    with open("credits.json", "r", encoding="utf-8") as f:
        c_data = json.load(f)

    def build_grid(items, img_size=64, per_row=6, show_sub=True):
        if not items:
            return ""
        lines = ["<table>"]
        for i in range(0, len(items), per_row):
            lines.append("  <tr>")
            for item in items[i:i + per_row]:
                name = item["name"]
                link = item.get("link", "#")
                avatar = item.get("avatar") or f"https://ui-avatars.com{name}&background=random"
                sub = item.get("badge") or item.get("role") or ""
                sub_html = f"<br /><sub>{sub}</sub>" if (show_sub and sub) else ""
                lines.append(
                    f'    <td align="center" width="130">'
                    f'<a href="{link}">'
                    f'<img src="{avatar}" width="{img_size}px;" alt="{name}"/><br />'
                    f'<sub><b>{name}</b></sub></a>{sub_html}'
                    f'</td>'
                )
            lines.append("  </tr>")
        lines.append("</table>\n")
        return "\n".join(lines)

    sections = []
    if c_data.get("top_sponsors"):
        sections.append("### 💎 Главные спонсоры\n" + build_grid(c_data["top_sponsors"], 84, 4, True))
    if c_data.get("sponsors"):
        sections.append("### 💎 Спонсоры\n" + build_grid(c_data["sponsors"], 64, 6, True))
    if c_data.get("team"):
        sections.append("### 🛠 Команда и помощники\n" + build_grid(c_data["team"], 64, 6, True))
    if c_data.get("backers"):
        sections.append("### ❤️ Поддержали проект\n" + build_grid(c_data["backers"], 48, 8, False))

    credits_html = "\n".join(sections).strip()

update_file("README.md", version, release_notes, credits_html)
update_file("README.en.md", version, release_notes, credits_html)

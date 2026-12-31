import json
import re

with open("credits.json", "r", encoding="utf-8") as f:
    data = json.load(f)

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

html = []

if data.get("top_sponsors"):
    html.append("### 💎 Главные спонсоры\n")
    html.append(build_grid(data["top_sponsors"], img_size=84, per_row=4, show_sub=True))

if data.get("team"):
    html.append("### 🛠 Команда и помощники\n")
    html.append(build_grid(data["team"], img_size=64, per_row=6, show_sub=True))

if data.get("backers"):
    html.append("### ❤️ Поддержали проект\n")
    html.append(build_grid(data["backers"], img_size=48, per_row=8, show_sub=False))

content = "\n".join(html).strip()

with open("README.md", "r", encoding="utf-8") as f:
    readme = f.read()

new_readme = re.sub(
    r"<!-- CREDITS:START -->.*?<!-- CREDITS:END -->",
    f"<!-- CREDITS:START -->\n{content}\n<!-- CREDITS:END -->",
    readme,
    flags=re.DOTALL,
)

with open("README.md", "w", encoding="utf-8") as f:
    f.write(new_readme)

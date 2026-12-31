import json
import re

with open("credits.json", "r", encoding="utf-8") as f:
    data = json.load(f)

html = []

if data.get("sponsors"):
    html.append("### 💎 Спонсоры\n<table><tr>")
    for s in data["sponsors"]:
        name = s["name"]
        link = s.get("link", "#")
        avatar = s.get("avatar", "https://github.com")
        tier = s.get("tier", "Sponsor")
        html.append(
            f'<td align="center"><a href="{link}">'
            f'<img src="{avatar}" width="64px;" alt="{name}"/><br />'
            f'<sub><b>{name}</b></sub></a><br /><sub>{tier}</sub></td>'
        )
    html.append("</tr></table>\n")

if data.get("team"):
    html.append("### 🛠 Участники\n<table><tr>")
    for m in data["team"]:
        name = m["name"]
        link = m.get("link", "#")
        avatar = m.get("avatar", "https://github.com")
        role = m.get("role", "")
        html.append(
            f'<td align="center"><a href="{link}">'
            f'<img src="{avatar}" width="64px;" alt="{name}"/><br />'
            f'<sub><b>{name}</b></sub></a><br /><sub>{role}</sub></td>'
        )
    html.append("</tr></table>")

content = "\n".join(html)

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

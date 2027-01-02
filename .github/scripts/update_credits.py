import html
import json
import os
import re
from urllib.parse import quote


def update_file(filepath, version, notes, credits_html):
    if not os.path.exists(filepath):
        return
    with open(filepath, "r", encoding="utf-8") as f:
        text = f.read()

    if version:
        text = re.sub(
            r"<!-- VERSION:START -->.*?<!-- VERSION:END -->",
            f"<!-- VERSION:START -->**v{html.escape(str(version))}**<!-- VERSION:END -->",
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


def build_grid(items, lang="ru", img_size=64, per_row=5, show_sub=True, show_contrib=True):
    if not items:
        return ""
    lines = ["<table>"]
    for i in range(0, len(items), per_row):
        lines.append("  <tr>")
        for item in items[i : i + per_row]:
            raw_name = item["name"]
            name = html.escape(raw_name)
            link = html.escape(item.get("link") or "#")
            avatar = item.get("avatar") or (
                f"https://ui-avatars.com{quote(raw_name)}&background=random&size={img_size * 2}"
            )

            if lang == "en":
                sub = item.get("status_en") or item.get("badge_en") or item.get("role_en") or item.get("status") or item.get("badge") or item.get("role") or ""
                contrib = item.get("contribution_en") or item.get("contribution") or ""
            else:
                sub = item.get("status") or item.get("badge") or item.get("role") or ""
                contrib = item.get("contribution") or ""

            sub_html = f"<br /><sub><b>{html.escape(sub)}</b></sub>" if (show_sub and sub) else ""
            contrib_html = f"<br /><sub><i>{html.escape(contrib)}</i></sub>" if (show_contrib and contrib) else ""

            lines.append(
                f'    <td align="center" valign="top" width="160">'
                f'<a href="{link}">'
                f'<img src="{html.escape(avatar)}" width="{img_size}px;" alt="{name}"/><br />'
                f'<sub><b>{name}</b></sub></a>{sub_html}{contrib_html}'
                f"</td>"
            )
        lines.append("  </tr>")
    lines.append("</table>\n")
    return "\n".join(lines)


def build_credits_markdown(c_data, lang="ru"):
    titles = {
        "ru": {
            "top_sponsors": "### 💎 Главные спонсоры\n",
            "sponsors": "### 🥇 Спонсоры\n",
            "team": "### 🛠 Команда и разработчики\n",
            "backers": "### ❤️ Поддержали проект\n",
        },
        "en": {
            "top_sponsors": "### 💎 Platinum Sponsors\n",
            "sponsors": "### 🥇 Sponsors\n",
            "team": "### 🛠 Team & Contributors\n",
            "backers": "### ❤️ Backers\n",
        },
    }[lang]

    sections = []
    if c_data.get("top_sponsors"):
        sections.append(
            titles["top_sponsors"]
            + build_grid(c_data["top_sponsors"], lang=lang, img_size=84, per_row=4, show_sub=True, show_contrib=True)
        )
    if c_data.get("sponsors"):
        sections.append(
            titles["sponsors"]
            + build_grid(c_data["sponsors"], lang=lang, img_size=64, per_row=5, show_sub=True, show_contrib=True)
        )
    if c_data.get("team"):
        sections.append(
            titles["team"]
            + build_grid(c_data["team"], lang=lang, img_size=64, per_row=4, show_sub=True, show_contrib=True)
        )
    if c_data.get("backers"):
        sections.append(
            titles["backers"]
            + build_grid(c_data["backers"], lang=lang, img_size=48, per_row=7, show_sub=True, show_contrib=False)
        )

    return "\n".join(sections).strip()


version, release_notes = None, None
if os.path.exists("version.json"):
    with open("version.json", "r", encoding="utf-8") as f:
        v_data = json.load(f)
    version = v_data.get("version")
    release_notes = v_data.get("release_notes")

credits_ru, credits_en = None, None
if os.path.exists("credits.json"):
    with open("credits.json", "r", encoding="utf-8") as f:
        c_data = json.load(f)
    credits_ru = build_credits_markdown(c_data, lang="ru")
    credits_en = build_credits_markdown(c_data, lang="en")

update_file("README.md", version, release_notes, credits_ru)
update_file("README.en.md", version, release_notes, credits_en)

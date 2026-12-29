# Localization

RoSH Memory uses stable translation keys. Starter dictionaries live in `frontend/src/i18n.tsx`; downloadable JSON templates are in `frontend/public/locales/`.

A custom language file must be UTF-8 JSON with this shape:

```json
{
  "code": "de",
  "messages": {
    "app.name": "RoSH Memory",
    "nav.overview": "Übersicht",
    "nav.gallery": "Galerie",
    "nav.catalogs": "Ordner",
    "nav.groups": "Gruppen",
    "nav.search": "Suche",
    "nav.calendar": "Zeitachse",
    "nav.processing": "Verarbeitung",
    "nav.models": "KI-Modelle",
    "nav.graph": "Wissensgraph",
    "nav.settings": "Einstellungen",
    "nav.accounts": "Konten & Sitzungen",
    "common.save": "Speichern",
    "common.cancel": "Abbrechen",
    "common.loading": "Laden…",
    "settings.appearance": "Darstellung",
    "settings.language": "Sprache",
    "settings.theme": "Farbschema",
    "settings.accent": "Akzentfarbe",
    "settings.backups": "Sicherungen"
  }
}
```

The UI validates the locale code, non-empty string values and required keys before saving it in this browser's local storage. Missing optional keys fall back to Russian. Add new visible UI text as a key; do not put user-facing copy directly into components. When adding a key, update the Russian and English dictionaries and the required-key list if it is essential to navigation or settings.

Theme and accent preferences are local to the browser profile. They do not change server-wide settings for other users.

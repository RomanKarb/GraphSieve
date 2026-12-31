# GraphSieve


## Localization, appearance and backups

- Interface preferences include dark, light and system themes, plus a custom accent color.
- Russian and English translation dictionaries use stable keys; developers can add locale JSON files. Custom locale JSON is validated and saved in the current browser profile. See [Localization](docs/LOCALIZATION.md).
- Scheduled/on-demand backups preserve the application database, media catalog structure, groups, permissions, graph/vector indexes, settings and SHA-256 fingerprints. Original media files are not copied. Optional AES-256-GCM encryption is available. See [Backups](docs/BACKUPS.md).

**Локальная AI-библиотека фотографий, видео и воспоминаний.** GraphSieve индексирует ваши медиакаталоги, извлекает метаданные, транскрибирует аудио, строит семантический поиск и граф взаимосвязей. Интерфейс работает в браузере на компьютере и в локальной сети.

[English version](README.en.md) · [Сообщить об ошибке](https://github.com/RomanKarb/GraphSieve/issues) · [Участие в разработке](CONTRIBUTING.md) · [Публикация на GitHub](GITHUB_PUBLISHING.md)

> **Статус проекта: предварительный выпуск (<!-- VERSION:START -->**v0.15.33**<!-- VERSION:END -->).** Проект активно развивается. Перед использованием единственной копии важных данных сделайте резервную копию. Реальная производительность и совместимость зависят от оборудования, ОС, моделей и установленных медиакодеков.

### Что нового в последнем обновлении
<!-- RELEASE_NOTES:START -->
Переработан жизненный цикл обновлений. Добавлен отдельный WebSocket-канал менеджера обновлений, который переживает перезапуск backend и сохраняет состояние в атомарном файле: прогресс, фаза, сообщение, прошедшее время и конечный результат восстанавливаются после F5. Прогресс отражает реальные операции: загрузка архива и размер в МБ, распаковка и количество файлов, замена файлов, установка Python/npm-зависимостей, сборка frontend и проверка запуска. Для длительных pip/npm-команд показывается честный неопределённый прогресс с heartbeat, без фальшивого процента. Исправлена проверка запуска после обновления: updater принимает здоровый manager PID, перезапущенный watchdog, и проверяет свежесть state.json, manager.pid, реальный процесс, HTTP health-check API и frontend в течение стабильного интервала вместо проверки только исходного Popen PID. Перед откатом watchdog и реальные процессы GraphSieve останавливаются с проверкой их командной строки; state.json нормализуется, терминальные статусы не могут быть перезаписаны поздним heartbeat. Страница после перезагрузки подтверждает retained update.installing по durable progress, переподключается к WebSocket и завершает экран при терминальном событии даже до восстановления API. Добавлены тесты прогресса, защиты terminal state, watchdog PID и health-check.
<!-- RELEASE_NOTES:END -->


## Возможности

- Индексация фотографий и видео из нескольких каталогов и дисков без перемещения оригиналов.
- Извлечение EXIF, дат, размеров, GPS и технических метаданных видео.
- Анализ фотографий и кадров видео через локальные модели Ollama; PySceneDetect выбирает границы сцен, FFmpeg извлекает ограниченное число кадров.
- Извлечение аудиодорожек и распознавание речи через `faster-whisper`.
- OCR через Tesseract OCR (необязательно).
- Локальные метаданные в SQLite, векторный поиск через Qdrant и граф взаимосвязей через Kuzu.
- Поиск по имени, пути, описаниям, OCR, транскрипциям и текстовым векторам; опциональный мультимодальный SigLIP добавляет поиск текстом по содержимому изображений.
- Группы, события-кандидаты, календарь, галерея, граф и AI Memory Chat по индексированным материалам.
- Независимые постоянные очереди хеширования, AI-анализа и SigLIP-визуальных эмбеддингов с восстановлением после перезапуска и повтором временных ошибок.
- Полный поиск медиа на локальных дисках с паузой, продолжением, остановкой и ограничением нагрузки.
- Независимые настройки фонового наблюдения, автообнаружения новых папок, AI-анализа, создания и наполнения групп.
- Пресеты `server_full`, `balanced`, `quiet`, `media_server` и `manual` с возможностью менять каждый параметр отдельно.
- XXH3-128 + SHA-256 и опциональные perceptual hashes для точных и визуально похожих дубликатов.
- Адаптивный планировщик CPU/RAM/NVIDIA VRAM и опциональный NudeNet для дополнительной проверки 18+.
- Защищённое хранилище 18+, приватные группы, индивидуальные отметки медиа, разрешения пользователей и парольная разблокировка.
- Несколько аккаунтов и роли `owner`, `admin`, `viewer`.
- Доступ к веб-клиенту из локальной сети с телефона или другого компьютера.
- Интеграция с контекстным меню Windows Explorer.

## Скриншоты

Скриншоты интерфейса пока не включены в репозиторий. Приветствуются PR с актуальными скриншотами без личных фотографий, имён, путей и другой приватной информации.

## Архитектура

| Часть | Технологии |
|---|---|
| Backend API | Python 3.12+, FastAPI, SQLAlchemy |
| Web UI | React 18, TypeScript, Vite |
| Основная БД | SQLite по умолчанию |
| Векторное хранилище | Qdrant Local |
| Графовая БД | Kuzu |
| Локальные модели | Ollama |
| Видео и кадры | FFmpeg / ffprobe |
| Распознавание речи | faster-whisper |
| OCR | Tesseract OCR (необязательно) |
| Windows service/launcher | PowerShell, BAT, Python |

Локализация и внешний вид: [руководство по локализации](docs/LOCALIZATION.md). Резервные копии: [руководство по бэкапам](docs/BACKUPS.md).

Подробности: [архитектура](docs/ARCHITECTURE.md) · [фоновые политики и пресеты](docs/WORKLOAD_POLICIES.md) · [расширенная обработка медиа](docs/ADVANCED_MEDIA.md).

## Быстрый запуск на Windows 10/11 x64

### Требования

- Windows 10 или Windows 11 x64.
- Node.js 22 или новее (рекомендуется актуальная LTS-версия).
- Доступ к интернету для первоначальной установки зависимостей и загрузки моделей.
- Ollama — для AI-функций.
- FFmpeg и `ffprobe` — для обработки видео.
- Tesseract OCR — опционально, для OCR.

Python вручную устанавливать не требуется: `УСТАНОВИТЬ.bat` скачивает локальные инструменты Python в `.runtime` рядом с проектом и создаёт `backend/.venv`. Node.js, FFmpeg, Tesseract и Ollama устанавливаются отдельно.

### Установка

1. Скачайте репозиторий через **Code → Download ZIP** или клонируйте его:
   ```powershell
   git clone https://github.com/RomanKarb/GraphSieve.git
   cd REPOSITORY
   ```
2. Установите Node.js. Для видео установите FFmpeg и добавьте `ffmpeg.exe` и `ffprobe.exe` в `PATH`.
3. Установите Ollama: <https://ollama.com/download>.
4. Запустите `УСТАНОВИТЬ.bat` из корня проекта.
5. После завершения запустите `ЗАПУСТИТЬ.bat`.
6. Откроется веб-интерфейс по адресу `http://127.0.0.1:5173` (если порт не менялся).
7. При первом запуске создайте владельца на самом компьютере. После этого владелец сможет создавать аккаунты для других пользователей.
8. Добавьте каталоги с фотографиями и видео в разделе **Каталоги**.

В корне проекта предусмотрено два основных BAT-файла:

- `УСТАНОВИТЬ.bat` — загрузка локального Python runtime и установка зависимостей.
- `ЗАПУСТИТЬ.bat` — запуск фоновой службы и автоматическое открытие веб-интерфейса.

Остановка службы выполняется из веб-админки: **Настройки → Фоновая работа GraphSieve → Остановить систему**. Контекстное меню Windows добавляется и удаляется из раздела настроек.

> Установщик использует локальный каталог `.runtime`. Не удаляйте его, `backend/.venv`, `frontend/node_modules` и `backend/data` при обычном обновлении проекта.

## Фоновые задачи и автоматизация

Полный поиск дисков запускается вручную из **Настройки → Поиск медиа на дисках**. Он проходит доступные фиксированные диски и, если включено, съёмные носители. Поиск можно поставить на паузу, продолжить или остановить; уже сохранённые записи не теряются. Системные каталоги, каталоги разработки и служебные папки исключаются.

Для постоянной работы доступны отдельные политики:

| Параметр | Что делает |
|---|---|
| Наблюдать подключённые каталоги | Следит за изменениями в выбранных каталогах через filesystem events с debounce. |
| Автоматически регистрировать новые папки | Создаёт записи каталогов для новых вложенных папок внутри наблюдаемых корней. |
| AI-анализировать новые/изменённые файлы | Ставит такие файлы в очередь AI; тяжёлые задачи выполняются последовательно. |
| Создавать группы автоматически | Создаёт папочные коллекции и повторно используемые тематические группы, найденные локальной AI-моделью. |
| Автоматически наполнять группы | Добавляет подходящие файлы в существующие папочные и семантические группы. |
| Режим низкой нагрузки | Снижает темп фонового worker и discovery; длительные вызовы модели безопасно завершаются на границе задачи. |

Пресет — это стартовый профиль, а не блокировка настроек:

| Пресет | Назначение |
|---|---|
| `server_full` | Постоянное наблюдение, новые папки, AI и группы. Для отдельного сервера с запасом ресурсов. |
| `balanced` | Автоматическая обработка с ограниченной последовательной нагрузкой. |
| `quiet` | Лёгкое наблюдение; AI и группы выполняются по отдельному решению. |
| `media_server` | Приоритет отдачи уже индексированных медиа; без автоматического AI. |
| `manual` | Без постоянного наблюдения и автоматического AI; каталоги и анализ запускаются вручную. |

После выбора пресета можно отдельно включать и выключать каждую политику. Повторный обход не создаёт дубликаты записей: он применяет актуальные правила к уже известным файлам.

## Защита 18+ и приватные группы

Защита реализована на backend, а не только визуальной плашкой:

- Материал можно вручную пометить как 18+ независимо от групп.
- Папки с явными маркерами вроде `18+`, `NSFW`, `adult` автоматически закрывают вложенные медиа при индексации.
- Если локальная AI-модель сообщает о вероятном взрослом содержимом, уверенное срабатывание помечается как 18+, а сомнительное остаётся скрытым со статусом проверки.
- Удаление файла из защищённой группы или удаление самой группы не снимает индивидуальную отметку приватности с файла.
- Владелец отдельно разрешает аккаунту просмотр 18+. Далее группа может ограничиваться владельцем/администраторами, выбранными пользователями или отдельным паролем.
- Общий сейф 18+ поддерживает дополнительный пароль и временную разблокировку текущей сессии. Закрытая плашка не раскрывает имя файла, путь, описание или thumbnail. Пять неверных попыток пароля дают 15-минутную паузу; агрегированная статистика для не-владельцев также не учитывает скрытые материалы.
- Защита применяется к выдаче галереи, поиску, календарю, графу, группам, миниатюрам и прямому доступу к оригиналам.

Автоматическая классификация не является безошибочной экспертизой и может пропустить контент или дать ложное срабатывание. Для важных материалов используйте ручную отметку и регулярно проверяйте очередь сомнительных результатов. Не используйте приложение как систему возрастной модерации или контроля законности контента.

**Важно:** обычные группы и библиотека в целом остаются общими для аккаунтов. Отдельные ACL сделаны для защищённых 18+ групп; это не полноценная система приватных альбомов для любых типов контента.

## AI-модели

Ollama устанавливается отдельно. Пример начального набора моделей:

```powershell
ollama pull llava:7b
ollama pull qwen2.5:7b
ollama pull nomic-embed-text
```

Названия моделей можно изменить в интерфейсе. Мультимодальная vision-модель должна поддерживать изображения. Условия лицензирования и использования весов моделей определяются авторами конкретной модели и не меняются лицензией GraphSieve.

Первый запуск `faster-whisper` может загрузить выбранную модель распознавания речи. Загрузка моделей требует интернета; сама обработка после загрузки выполняется локально.

## Доступ с телефона и других устройств в локальной сети

1. Сначала создай аккаунт владельца на компьютере через `127.0.0.1`.
2. Открой **Настройки → Локальная сеть и адрес сервера**.
3. Включи LAN-доступ и выбери свободный клиентский порт.
4. Примени настройки и перезапусти службу.
5. Открой показанный адрес с телефона, подключённого к той же сети Wi-Fi.

Backend API по умолчанию остаётся на loopback-интерфейсе; в LAN публикуется клиентский порт с проксированием запросов к API. Не пробрасывайте порт роутера в публичный интернет. HTTP в обычной локальной сети не шифрует трафик. Для доступа через недоверенные сети используйте VPN и HTTPS/TLS.

## Хранение данных и конфиденциальность

По умолчанию служебные данные расположены в `backend/data/`:

- `SQLite` — локальная база библиотеки (путь существующей установки сохраняется при обновлениях);
- `qdrant/` — локальное векторное хранилище;
- `graph/` — графовая БД Kuzu;
- `thumbnails/` и `frames/` — миниатюры и извлечённые кадры;
- `auth_secret.key` — локальный секрет подписи access-токенов.

Исходные медиафайлы остаются в подключённых каталогах. GraphSieve не должен перемещать или переписывать оригиналы. При этом описания, OCR, транскрипции, эмбеддинги, миниатюры и метаданные сохраняются в локальной базе приложения.

Если нужно вынести базу на другой диск, скопируйте `backend/.env.example` в `backend/.env` и измените пути **до первого запуска**, например:

```dotenv
DATA_DIR=E:/GraphSieveData
DATABASE_URL=sqlite:///E:/GraphSieveData/graphsieve.db
QDRANT_LOCAL=true
QDRANT_LOCAL_PATH=E:/GraphSieveData/qdrant
KUZU_PATH=E:/GraphSieveData/graph
```

`backend/.env` и каталог `backend/data/` исключены из Git. Не публикуйте базы, секреты, личные медиафайлы, OCR или транскрипции.

Дополнительная информация: [политика приватности](docs/PRIVACY.md) и [безопасность](SECURITY.md).

## Ограничения текущей версии

- AI Memory Chat отвечает на основе уже проиндексированных описаний, OCR и транскрипций; пока медиа не обработано, ответы могут быть неполными.
- Автоматические события-кандидаты в основном опираются на каталоги и даты. Это не гарантирует, что все материалы одного дня относятся к одному реальному событию.
- Векторизация изображений в текущей реализации опирается на текстовые описания/контекст; это не равнозначно универсальному поиску по сырым пикселям.
- Детекция лиц отключена по умолчанию. Она отмечает области лиц, но не устанавливает личность и не выполняет надёжную кластеризацию одного человека между разными фотографиями.
- OCR требует отдельной установки Tesseract и языковых данных, например `rus` и `eng`.
- Для видео необходимы `ffmpeg` и `ffprobe` в `PATH`.
- Все пользователи работают с одной общей медиатекой. Индивидуальные ACL доступны для защищённых 18+ групп; обычные группы остаются общими.
- Система авторизации и LAN-доступ не проходили независимый профессиональный аудит безопасности. Не выставляйте приложение в публичный интернет.
- Скрипты установки и фонового запуска ориентированы на Windows. Ручной запуск backend/frontend на других ОС возможен для разработчиков, но не является поддерживаемым установщиком сценарием.

## Разработка

См. [CONTRIBUTING.md](CONTRIBUTING.md) и [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

Минимальные локальные проверки:

```powershell
# Python: синтаксическая проверка
python -m compileall -q service.py backend/app desktop/windows

# Frontend
cd frontend
npm install
npm run build
```

GitHub Actions выполняет эти проверки при push и pull request. Полноценные интеграционные тесты с Ollama, Qdrant/Kuzu, FFmpeg и Windows Explorer требуют соответствующей среды и пока не запускаются в CI.

## Публикация на GitHub

Перед первым публичным push проверь список файлов, замени URL-заглушки `RomanKarb/GraphSieve` и включи Private vulnerability reporting. Подробный чек-лист находится в [GITHUB_PUBLISHING.md](GITHUB_PUBLISHING.md).

## Лицензия

Исходный код GraphSieve распространяется по **GNU General Public License v3.0 only (GPL-3.0-only)**. Полный текст находится в [LICENSE](LICENSE).

GPLv3 разрешает запуск, изучение, изменение и распространение программы на условиях этой лицензии. При распространении модифицированных версий необходимо соблюдать требования GPLv3, в том числе предоставлять соответствующий исходный код и сохранять уведомления об авторских правах и лицензии.

Сторонние библиотеки, Ollama, FFmpeg, Tesseract и загружаемые AI-модели лицензируются отдельно. См. [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Лицензия проекта не даёт прав на фотографии, видео, документы и другие данные пользователя.


### Навигация, приватность и автоматизация 0.7.0

Все разделы имеют отдельные адреса: `/overview`, `/gallery`, `/catalogs`, `/groups`, `/search`, `/memory-chat`, `/timeline`, `/duplicates`, `/knowledge-graph`, `/faces`, `/processing`, `/models`, `/settings` и `/accounts`. Прямые ссылки поддерживают обновление страницы и открытие нужного раздела. Переходы между разделами анимированы Framer Motion. Все интерактивные элементы используют единую систему размеров, состояний наведения и фокуса; переключатели, флажки и ползунки стилизованы отдельно. Служба останавливается через управляющий сигнал диспетчеру с резервным завершением процессов текущего экземпляра.

See [`docs/ROUTES.md`](docs/ROUTES.md) for all frontend URLs.


Release 0.7.0 adds configurable discovery/monitoring/AI/group policies and protected 18+ media workflows. See the 0.7.0 changelog entry and privacy guide for details.

Release 0.10.0 adds scene-aware video sampling, perceptual hashes, adaptive resource scheduling, optional NudeNet and a persistent SigLIP visual index. Release 0.9.0 separated discovery, hashing and AI analysis into durable stages. See `docs/PROCESSING_PIPELINE.md`.


## Processing architecture (0.11.0)

GraphSieve separates lightweight file discovery and hashing from AI inference.

- Discovery records paths and metadata without running vision or speech models.
- A persistent SQLite `hash_jobs` queue computes XXH3-128 (when `xxhash` is installed) and SHA-256 in one streaming pass.
- Exact duplicate detection uses the fast hash, SHA-256, and file identity metadata; perceptual similarity remains a separate image/video-frame feature.
- Only after hashing completes, the worker may enqueue AI analysis when automatic AI analysis is enabled.
- Queue rows survive restarts. Expired processing leases are reclaimed; originals are never moved or renamed.
- `GET /api/queue/hash-status` exposes the hashing worker and pending/done/failed counts to authenticated administrators.

SQLite WAL is enabled by the database connection configuration only where explicitly supported; do not place the live SQLite database on a network share.


## Processing pipeline (0.11.0)

File discovery, hashing and AI analysis are separate stages. A persistent SQLite queue computes streaming XXH3-128 and SHA-256 before optional AI inference. Existing records without hashes are backfilled without automatically re-running completed AI analysis. See [Processing pipeline](docs/PROCESSING_PIPELINE.md).

## Исправление отсутствующей frontend-зависимости

Установщик проверяет не только наличие Vite и служебного маркера, но и наличие **всех** пакетов, объявленных в `frontend/package.json` (включая `framer-motion`). Если пакет отсутствует, `УСТАНОВИТЬ.bat` повторно выполняет `npm install --include=dev`. После изменения `package.json` или `package-lock.json` production-сборка запускается повторно.

Если npm сообщает об ошибке сети, проверь доступ к `https://registry.npmjs.org/` и повтори `УСТАНОВИТЬ.bat`. Предупреждение uv о существующем `python3.12.exe` в `%USERPROFILE%\.local\bin` не является причиной ошибки, если локальный Python успешно установлен в `.runtime\python` и найден установщиком.


## Module manager and setup wizard (0.11.0)

The settings area is split into tabs for general settings, appearance/backups, and local modules. The module manager scans PATH and common Windows installation locations, allows project-local Python package installation/removal, stores custom executable/model paths, configures the Ollama URL, and offers hardware-based model recommendations. First owner creation opens a quick setup wizard.

External Windows tools (Ollama, FFmpeg, Tesseract) can be installed/removed through an explicit `winget` action when Windows Package Manager is available. The application never deletes arbitrary files or directories as a module-uninstall operation. Core database/runtime packages are protected from removal.

Audio engines exposed by the manager: Faster-Whisper (default), WhisperX, Vosk (requires a downloaded language model directory), and whisper.cpp (requires `whisper-cli` plus a compatible `ggml-*.bin` model under `.runtime/models`). sherpa-onnx is shown as a future integration and is not selectable yet.

Theme preference supports dark/light/system. Accent color is applied through shared CSS variables. Custom themes and locale preferences are stored locally in the browser.


## Спонсоры и участники проекта

<!-- CREDITS:START -->
### 💎 Главные спонсоры
<table>
  <tr>
    <td align="center" width="130"><a href="https://t.me"><img src="https://github.com/RomanKarb.png?size=100" width="84px;" alt="MegaSponsor"/><br /><sub><b>MegaSponsor</b></sub></a><br /><sub>💎 Главный спонсор</sub></td>
  </tr>
</table>

### 🛠 Команда и помощники
<table>
  <tr>
    <td align="center" width="130"><a href="https://github.com/RomanKarb"><img src="https://github.com/RomanKarb.png?size=100" width="64px;" alt="RoSHkam"/><br /><sub><b>RoSHkam</b></sub></a><br /><sub>👑 Автор и разработчик</sub></td>
  </tr>
</table>

### ❤️ Поддержали проект
<table>
  <tr>
    <td align="center" width="130"><a href="https://github.com"><img src="https://github.com/RomanKarb.png?size=100" width="48px;" alt="Donater1"/><br /><sub><b>Donater1</b></sub></a></td>
  </tr>
</table>
<!-- CREDITS:END -->


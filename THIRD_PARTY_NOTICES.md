# Third-party software and model notices

RoSH Memory's first-party source code is licensed under GPL-3.0-only. The following tools and libraries are separate projects. Their own license texts and terms apply; this file does not relicense them or grant rights to bundled/downloaded models.

## Direct application dependencies

### Python

- FastAPI — <https://github.com/fastapi/fastapi>
- SQLAlchemy — <https://github.com/sqlalchemy/sqlalchemy>
- Pydantic Settings — <https://github.com/pydantic/pydantic-settings>
- HTTPX — <https://github.com/encode/httpx>
- Pillow — <https://github.com/python-pillow/Pillow>
- pillow-heif — <https://github.com/bigcat88/pillow_heif>
- Watchdog — <https://github.com/gorakhargosh/watchdog>
- faster-whisper — <https://github.com/SYSTRAN/faster-whisper>
- Qdrant Client — <https://github.com/qdrant/qdrant-client>
- Kuzu — <https://github.com/kuzudb/kuzu>
- pytesseract — <https://github.com/madmaze/pytesseract>
- OpenCV — <https://github.com/opencv/opencv>
- psutil — <https://github.com/giampaolo/psutil>
- argon2-cffi — <https://github.com/hynek/argon2-cffi>
- PyJWT — <https://github.com/jpadilla/pyjwt>

### Web frontend

- React and React DOM — <https://github.com/facebook/react>
- Vite React plugin — <https://github.com/vitejs/vite-plugin-react>
- React Router — <https://github.com/remix-run/react-router>
- Recharts — <https://github.com/recharts/recharts>
- Zustand — <https://github.com/pmndrs/zustand>
- Lucide React — <https://github.com/lucide-icons/lucide>
- Vite — <https://github.com/vitejs/vite>
- TypeScript — <https://github.com/microsoft/TypeScript>

The authoritative license for each dependency is the license file and package metadata published by its maintainers for the exact version installed. Consult those sources before redistributing binaries or modified copies.

## External programs and model weights

- **Ollama** is installed separately and is not included in this repository: <https://ollama.com/>.
- **FFmpeg / ffprobe** are external tools and are not bundled by the project. FFmpeg build configurations can differ in enabled codecs and licensing; obtain builds from a source whose terms you understand.
- **Tesseract OCR** is optional and installed separately: <https://github.com/tesseract-ocr/tesseract>.
- **AI model weights** (for example, models pulled through Ollama or Hugging Face) have their own licenses, acceptable-use policies, and redistribution terms. Check each model's license before downloading, using, or redistributing it.

No third-party model weights, personal media, local databases, credentials, or generated user content should be committed to this repository.

- **Framer Motion** — React animation library, MIT License. Used for route transitions and interaction motion.


## Optional media intelligence dependencies

- **PySceneDetect** — BSD-3-Clause; used for scene-boundary detection when installed.
- **ImageHash** — BSD-2-Clause; used for perceptual image hashes and duplicate-frame suppression.
- **NudeNet** — see its upstream license and model-weight terms before enabling; optional and not installed by default.
- **Transformers / PyTorch** — see their upstream licenses and model-card terms; optional runtime for SigLIP. The selected model's license and usage terms apply independently.

# SPDX-License-Identifier: GPL-3.0-only
"""Low-impact, scheduled metadata/index backups. Original media is never copied."""
from __future__ import annotations
import hashlib, json, os, shutil, sqlite3, threading, time, zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from app.core.config import settings, resolve_data_path

class BackupService:
    def __init__(self):
        self._lock = threading.RLock(); self._stop = threading.Event(); self._thread = None
        self._state: dict[str, Any] = {"running": False, "last_backup": None, "last_error": None, "next_backup": None}
        self._config_path = resolve_data_path(settings.data_dir) / "backup_config.json"
        self.config = {"enabled": False, "destination": "", "interval_hours": 24, "encrypt": False, "retention_count": 30}
        self._encryption_password: str | None = None
        self._load()

    def _load(self):
        try:
            if self._config_path.exists(): self.config.update(json.loads(self._config_path.read_text('utf-8')))
        except Exception: pass

    def save(self, payload: dict[str, Any]):
        with self._lock:
            dest = str(payload.get('destination', self.config.get('destination', ''))).strip()
            if payload.get('enabled') and not dest: raise ValueError('Укажи папку для резервных копий.')
            interval = max(1, min(720, int(payload.get('interval_hours', self.config.get('interval_hours', 24)))))
            encrypt = bool(payload.get('encrypt', self.config['encrypt']))
            retention = max(1, min(500, int(payload.get('retention_count', self.config.get('retention_count', 30)))))
            password = str(payload.get('password') or '')
            if password and len(password) < 12: raise ValueError('Пароль резервных копий должен содержать минимум 12 символов.')
            if encrypt and bool(payload.get('enabled', self.config['enabled'])) and not (password or self._encryption_password):
                raise ValueError('Для автоматических зашифрованных копий введи пароль длиной не менее 12 символов.')
            self.config = {"enabled": bool(payload.get('enabled', self.config['enabled'])), "destination": dest,
                           "interval_hours": interval, "encrypt": encrypt, "retention_count": retention}
            if password: self._encryption_password = password
            self._config_path.parent.mkdir(parents=True, exist_ok=True)
            self._config_path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), 'utf-8')
            self._ensure_thread()
            return self.status()

    def _ensure_thread(self):
        if self._thread and self._thread.is_alive(): return
        self._stop.clear(); self._thread = threading.Thread(target=self._scheduler, name='rosh-backups', daemon=True); self._thread.start()

    def start(self): self._ensure_thread()

    def _scheduler(self):
        while not self._stop.wait(30):
            if not self.config.get('enabled') or not self.config.get('destination'): continue
            last = self._state.get('last_backup')
            due = not last or (time.time() - float(self._state.get('last_backup_epoch', 0))) >= int(self.config['interval_hours']) * 3600
            if due and (not self.config.get('encrypt') or self._encryption_password):
                try: self.create(password=None, scheduled=True)
                except Exception as exc: self._state['last_error'] = str(exc)

    def status(self):
        return {**self.config, **self._state, "backup_contents": ["SQLite database", "Kuzu graph database", "Qdrant local index", "application settings", "media metadata and SHA-256 fingerprints"], "original_media_included": False, "encryption_key_loaded": bool(self._encryption_password), "encryption_note": "Пароль хранится только в памяти процесса."}

    @staticmethod
    def _sqlite_snapshot(source: Path, target: Path):
        if not source.exists(): return False
        target.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(str(source), timeout=30); dst = sqlite3.connect(str(target))
        try: src.backup(dst)
        finally: dst.close(); src.close()
        return True

    def create(self, password: str | None = None, scheduled: bool = False):
        with self._lock:
            if self._state.get('running'): raise RuntimeError('Резервное копирование уже выполняется.')
            cfg = dict(self.config); destination = Path(cfg.get('destination') or '').expanduser()
            if not str(destination): raise ValueError('Не задан каталог резервных копий.')
            destination.mkdir(parents=True, exist_ok=True)
            password = password or self._encryption_password
            if cfg.get('encrypt') and not password:
                raise ValueError('Для зашифрованной копии введи пароль.')
            if cfg.get('encrypt') and len(password or '') < 12:
                raise ValueError('Для резервных копий используй пароль длиной не менее 12 символов.')
            if cfg.get('encrypt') and scheduled and not (password or self._encryption_password):
                raise ValueError('Для автоматического шифрования введи пароль в настройках резервного копирования после запуска сервера.')
            self._state.update(running=True, last_error=None)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S'); work = resolve_data_path(settings.data_dir).parent / f'.rosh-backup-{stamp}'
        archive = destination / f'rosh-memory-{stamp}.zip'
        try:
            work.mkdir(parents=True, exist_ok=False)
            data_dir = resolve_data_path(settings.data_dir)
            db_url = str(__import__('app.db.database', fromlist=['engine']).engine.url)
            if db_url.startswith('sqlite:///'):
                db_path = Path(db_url.replace('sqlite:///', '', 1))
                if db_path.exists(): self._sqlite_snapshot(db_path, work / 'database' / 'rosh_memory.sqlite3')
            # Graph and local Qdrant contain derived indexes, not original photos/videos.
            for key, rel in [('graph', settings.kuzu_path), ('qdrant', settings.qdrant_local_path)]:
                src = resolve_data_path(rel)
                if src.exists(): shutil.copytree(src, work / 'indexes' / key, dirs_exist_ok=True, ignore=shutil.ignore_patterns('*.lock', '*.tmp'))
            (work / 'settings').mkdir(parents=True, exist_ok=True)
            for name in ('model_config.json', 'network_config.json', 'backup_config.json'):
                src = data_dir / name
                if src.exists(): shutil.copy2(src, work / 'settings' / name)
            # Manifest explicitly records the media fingerprints already stored in SQLite.
            manifest = {"format": 1, "created_at": datetime.now(timezone.utc).isoformat(), "app": "RoSH Memory",
                        "includes_original_media": False, "includes_media_paths_and_hashes": True,
                        "includes": ["database", "graph", "vector-index", "settings"]}
            (work / 'manifest.json').write_text(json.dumps(manifest, indent=2), 'utf-8')
            with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as z:
                for p in work.rglob('*'):
                    if p.is_file(): z.write(p, p.relative_to(work).as_posix())
            final = archive
            if cfg.get('encrypt'):
                from cryptography.hazmat.primitives.ciphers.aead import AESGCM
                import secrets
                salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
                key = hashlib.scrypt((password or '').encode(), salt=salt, n=2**15, r=8, p=1, maxmem=128 * 1024 * 1024, dklen=32)
                encrypted = AESGCM(key).encrypt(nonce, archive.read_bytes(), b'RoSH Memory backup v1')
                final = archive.with_suffix('.roshenc')
                final.write_bytes(b'ROSHBK01' + salt + nonce + encrypted); archive.unlink()
            self._state.update(last_backup=datetime.now(timezone.utc).isoformat(), last_backup_epoch=time.time(), last_file=str(final), last_error=None)
            # Keep a bounded number of archives so periodic backups cannot fill the destination forever.
            archives = sorted([*destination.glob('rosh-memory-*.zip'), *destination.glob('rosh-memory-*.roshenc')], key=lambda p: p.stat().st_mtime, reverse=True)
            for old in archives[max(1, int(cfg.get('retention_count', 30))):]:
                try: old.unlink()
                except OSError: pass
            return {"ok": True, "file": str(final), "encrypted": bool(cfg.get('encrypt')), "size_bytes": final.stat().st_size}
        except Exception as exc:
            self._state['last_error'] = str(exc); raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
            with self._lock: self._state['running'] = False

backup_service = BackupService()

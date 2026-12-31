# SPDX-License-Identifier: GPL-3.0-only
"""Local module discovery and safe project-environment management."""
from __future__ import annotations
import importlib.util, json, os, shutil, subprocess, sys, urllib.request, urllib.error, zipfile, tempfile, hashlib, threading, logging
from urllib.parse import urlsplit, urlunsplit
import ipaddress
from pathlib import Path
from app.core.config import settings, resolve_data_path


logger = logging.getLogger(__name__)


def normalize_ollama_base_url(value: str | None) -> str:
 """Normalize an Ollama server URL to its origin/prefix, never an API endpoint."""
 raw = str(value or getattr(settings, 'ollama_url', 'http://127.0.0.1:11434')).strip()
 if not raw:
  raw = 'http://127.0.0.1:11434'
 parsed = urlsplit(raw)
 if parsed.scheme.casefold() not in {'http', 'https'} or not parsed.netloc:
  raise ValueError('URL Ollama должен содержать http(s)://, хост и необязательный порт.')
 if parsed.username or parsed.password:
  raise ValueError('Не указывай логин и пароль в URL локальной Ollama.')
 path = parsed.path.rstrip('/')
 for suffix in ('/api', '/v1'):
  if path.casefold().endswith(suffix):
   path = path[:-len(suffix)].rstrip('/')
   break
 return urlunsplit((parsed.scheme.casefold(), parsed.netloc, path, '', '')).rstrip('/')


def ollama_uses_environment_proxy(base_url: str) -> bool:
 """Use environment proxies for remote Ollama hosts, never for loopback."""
 host = (urlsplit(str(base_url or '')).hostname or '').strip().casefold()
 if host == 'localhost':
  return False
 try:
  return not ipaddress.ip_address(host).is_loopback
 except ValueError:
  return True


def check_ollama_connection(base_url: str, timeout: float = 6.0) -> tuple[bool, str]:
 """Check the daemon API without a fragile one-second timeout or a doubled /api path."""
 try:
  base = normalize_ollama_base_url(base_url)
 except Exception as exc:
  return False, str(exc)
 errors = []
 opener = (
  urllib.request.build_opener(urllib.request.ProxyHandler({}))
  if not ollama_uses_environment_proxy(base)
  else urllib.request.build_opener()
 )
 for endpoint in ('/api/version', '/api/tags'):
  request = urllib.request.Request(
   base + endpoint,
   headers={'Accept': 'application/json', 'User-Agent': 'GraphSieve'},
  )
  try:
   with opener.open(request, timeout=timeout) as response:
    if int(getattr(response, 'status', 200) or 200) == 200:
     return True, ''
    errors.append(f'{endpoint}: HTTP {response.status}')
  except urllib.error.HTTPError as exc:
   errors.append(f'{endpoint}: HTTP {exc.code}')
   if endpoint == '/api/version' and exc.code in (404, 405, 500, 502, 503):
    continue
   break
  except Exception as exc:
   errors.append(f'{endpoint}: {type(exc).__name__}: {exc}')
   break
 return False, '; '.join(errors)[:800] or 'Ollama не ответила на health-check.'

MODULES = {
 'ollama': {'title':'Ollama','kind':'service','binary':'ollama','imports':[],'url':'http://127.0.0.1:11434','install':'Install Ollama via winget or https://ollama.com/download','external_id':'Ollama.Ollama'},
 'tesseract': {'title':'Tesseract OCR','kind':'binary','binary':'tesseract','imports':[],'install':'winget install --id UB-Mannheim.TesseractOCR -e','external_id':'UB-Mannheim.TesseractOCR'},
 'rapidocr_cyrillic': {'title':'RapidOCR · PP-OCRv5 Cyrillic','kind':'model','binary':'','imports':[],'project_managed':True,'removable':False,'install':'Автозагрузка официальной пары cyrillic_PP-OCRv5_rec_mobile.onnx + ppocrv5_cyrillic_dict.txt (rus + eng) в backend/data/models/ocr/.'},
 'adaface_ir101': {'title':'AdaFace IR-101 WebFace12M','kind':'model','binary':'','imports':['safetensors'],'package':'safetensors','packages':['safetensors>=0.4,<1'],'project_managed':True,'removable':False,'install':'Этап 8 · 512D face embeddings. HF backbone safetensors ~261 MB, проверка SHA-256 перед загрузкой; требуется PyTorch CPU/CUDA.'},
 'ffmpeg': {'title':'FFmpeg','kind':'binary','binary':'ffmpeg','imports':[],'install':'winget install --id Gyan.FFmpeg.Shared -e','external_id':'Gyan.FFmpeg.Shared'},
 'ffprobe': {'title':'FFprobe','kind':'binary','binary':'ffprobe','imports':[],'install':'Install FFmpeg (includes ffprobe)'},
 'pyscenedetect': {'title':'PySceneDetect','kind':'python','binary':'','imports':['scenedetect'],'package':'scenedetect','removable':True},
 'faster_whisper': {'title':'Faster-Whisper','kind':'python','binary':'','imports':['faster_whisper'],'package':'faster-whisper','install_packages':['faster-whisper','av<19'],'install':'faster-whisper + совместимый PyAV (av<19)','removable':True},
 'whisperx': {'title':'WhisperX','kind':'python','binary':'','imports':['whisperx'],'package':'whisperx'},
 'whisper_cpp': {'title':'whisper.cpp','kind':'binary','binary':'whisper-cli','imports':[],'install':'Загрузить официальный Windows x64 CPU архив в .runtime/tools/whisper.cpp; модель GGML скачивается отдельно.' ,'project_managed':True},
 'vosk': {'title':'Vosk','kind':'python','binary':'','imports':['vosk'],'package':'vosk'},
 'sherpa_onnx': {'title':'sherpa-onnx','kind':'python','binary':'','imports':['sherpa_onnx'],'package':'sherpa-onnx'},
 'kuzu': {'title':'Kuzu Graph DB','kind':'python','binary':'','imports':['kuzu'],'package':'kuzu','removable':True},
 'qdrant_embedded': {'title':'Embedded Qdrant','kind':'python','binary':'','imports':['qdrant_client'],'package':'qdrant-client','removable':True},
 'pytorch_cuda': {'title':'PyTorch GPU backend (NVIDIA CUDA)','kind':'python','binary':'','imports':['torch','torchvision','torchaudio'],'package':'torch','packages':['torch==2.8.0','torchvision==0.23.0','torchaudio==2.8.0'],'install':'Совместимый PyTorch 2.8.0 + TorchVision 0.23.0 + TorchAudio 2.8.0 (CUDA 12.6).','removable':False,'cuda_index_url':'https://download.pytorch.org/whl/cu126','cpu_index_url':'https://download.pytorch.org/whl/cpu'},
 'rapidocr_cuda': {'title':'RapidOCR GPU backend (ONNX Runtime CUDA)','kind':'python','binary':'','imports':['onnxruntime'],'package':'onnxruntime-gpu','packages':['onnxruntime-gpu==1.20.0'],'install':'ONNX Runtime GPU 1.20.0 · CUDA 12.x · cuDNN 9 · CUDAExecutionProvider для RapidOCR.','removable':False},
 'siglip': {'title':'SigLIP 2 · Multilingual Visual Search','kind':'python','binary':'','imports':['torch','transformers','sentencepiece','google.protobuf'],'package':'transformers','packages':['transformers>=4.50.0','sentencepiece>=0.2.0,<1','protobuf>=4.25.3,<7'],'install':'SigLIP 2 multilingual checkpoint + Transformers, SentencePiece и Protobuf; CUDA PyTorch проверяется отдельно.'},
 'nudenet': {'title':'NudeNet','kind':'python','binary':'','imports':['nudenet'],'package':'NudeNet'},
 'rawpy': {'title':'RAW photo decoder (LibRaw)','kind':'python','binary':'','imports':['rawpy'],'package':'rawpy','install':'LibRaw decoder for camera RAW previews.','removable':True},
 'mutagen': {'title':'Audio metadata (Mutagen)','kind':'python','binary':'','imports':['mutagen'],'package':'mutagen','install':'Fast ID3/Vorbis/MP4 metadata reader.','removable':True},
 'soundfile': {'title':'Audio sample reader (SoundFile)','kind':'python','binary':'','imports':['soundfile'],'package':'soundfile','install':'Optional bounded audio sample reader.','removable':True},
 'webrtcvad': {'title':'Voice activity detection','kind':'python','binary':'','imports':['webrtcvad'],'package':'webrtcvad-wheels','install':'Optional fast speech/VAD gate for Whisper.','removable':True},
}

RAPIDOCR_CYRILLIC_MODEL_URL = 'https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv5/rec/cyrillic_PP-OCRv5_rec_mobile.onnx'
RAPIDOCR_CYRILLIC_MODEL_SHA256 = '90f761b4bfcce0c8c561c0cb5c887b0971d3ec01c32164bdf7374a35b0982711'
RAPIDOCR_CYRILLIC_DICT_URL = 'https://raw.githubusercontent.com/PaddlePaddle/PaddleOCR/5cf92330404ea5860077b488557bdce2268e980e/ppocr/utils/dict/ppocrv5_cyrillic_dict.txt'
RAPIDOCR_CYRILLIC_DICT_SHA256 = 'db40aa52ceb112055be80c694afdf655d5d2c4f7873704524cc16a447ca913ba'

PIP_ALLOWLIST={pkg for v in MODULES.values() for pkg in ([v.get('package')] if v.get('package') else []) + v.get('packages',[]) + v.get('install_packages',[])}
PIP_ALLOWLIST.update({
 'torch==2.8.0','torchvision==0.23.0','torchaudio==2.8.0','faster-whisper>=1.2.0',
 'onnxruntime','onnxruntime==1.20.1','onnxruntime-gpu','onnxruntime-gpu==1.20.0',
})

def _pytorch_install_packages(python_executable: str) -> list[str]:
 """Return one resolver transaction for the CUDA 12.6 PyTorch stack.

 WhisperX 3.x constrains torch to ~=2.8.0; keep its matching torchvision and
 torchaudio wheels pinned too. Include Faster-Whisper in the same resolver run
 when WhisperX is present so pip can reconcile its declared dependency.
 """
 packages = ['torch==2.8.0', 'torchvision==0.23.0', 'torchaudio==2.8.0']
 requirements_files = [_project_root() / 'backend' / 'requirements.txt', _project_root() / 'backend' / 'requirements-advanced.txt']
 project_declares_whisperx = any(path.is_file() and 'whisperx' in path.read_text(encoding='utf-8', errors='ignore').lower() for path in requirements_files)
 probe = subprocess.run(
  [python_executable, '-c', "import importlib.util; print(int(importlib.util.find_spec('whisperx') is not None))"],
  capture_output=True, text=True, timeout=30, cwd=str(_project_root())
 )
 whisperx_present = probe.returncode == 0 and probe.stdout.strip().splitlines()[-1:] == ['1']
 if whisperx_present or project_declares_whisperx:
  packages.append('faster-whisper>=1.2.0')
 return packages


def _onnxruntime_providers(python_executable: str) -> tuple[list[str], str]:
 """Read ONNX Runtime providers in the exact backend Python environment."""
 probe = subprocess.run(
  [python_executable, '-c', "import json,onnxruntime as ort; print(json.dumps({'version':ort.__version__,'providers':ort.get_available_providers()}))"],
  capture_output=True, text=True, timeout=30, cwd=str(_project_root())
 )
 if probe.returncode != 0:
  return [], (probe.stderr or probe.stdout or 'ONNX Runtime не импортируется')[-1200:]
 try:
  payload=json.loads(probe.stdout.strip().splitlines()[-1])
  return list(payload.get('providers') or []), str(payload.get('version') or '')
 except Exception as exc:
  return [], f'Не удалось разобрать сведения ONNX Runtime: {exc}'


def _ensure_onnxruntime_cuda(python_executable: str, log=None) -> list[str]:
 """Replace a legacy CPU ONNX Runtime install with the pinned CUDA wheel and verify its provider."""
 def say(message):
  if log: log(message)
 providers, version = _onnxruntime_providers(python_executable)
 if 'CUDAExecutionProvider' in providers:
  say(f'ONNX Runtime {version}: CUDAExecutionProvider уже доступен.')
  return providers

 say(f'ONNX Runtime {version or "не установлен"} не содержит CUDAExecutionProvider. Подготавливаю GPU wheel 1.20.0.')
 # The CPU and GPU wheels write into the same onnxruntime Python namespace.
 # Remove the CPU distribution first; never leave both distributions installed.
 removed=_run_python_package_manager(
  'uninstall', ['onnxruntime'], 300, log, python_executable=python_executable
 )
 if removed.returncode != 0:
  raise RuntimeError(
   'Не удалось удалить старую CPU-сборку ONNX Runtime. '
   'Закрой GraphSieve и повтори установку после перезапуска backend. '
   + (removed.stderr or removed.stdout or '')[-1200:]
  )

 installed=_run_python_package_manager(
  'install', ['onnxruntime-gpu==1.20.0'], 1800, log,
  force_reinstall=True, python_executable=python_executable
 )
 if installed.returncode != 0:
  # Restore a usable CPU runtime rather than leaving the backend without OCR.
  _run_python_package_manager(
   'install', ['onnxruntime==1.20.1'], 900, log,
   python_executable=python_executable
  )
  raise RuntimeError(
   'Не удалось установить onnxruntime-gpu==1.20.0; возвращена CPU-сборка ONNX Runtime. '
   + (installed.stderr or installed.stdout or '')[-1600:]
  )

 providers, version = _onnxruntime_providers(python_executable)
 if 'CUDAExecutionProvider' not in providers:
  _run_python_package_manager(
   'uninstall', ['onnxruntime-gpu'], 300, log,
   python_executable=python_executable
  )
  _run_python_package_manager(
   'install', ['onnxruntime==1.20.1'], 900, log,
   python_executable=python_executable
  )
  raise RuntimeError(
   'GPU wheel установлен, но CUDAExecutionProvider не появился в runtime. '
   'Проверь CUDA 12.x, cuDNN 9, драйвер NVIDIA и Visual C++ Runtime.'
  )
 say(f'ONNX Runtime {version}: доступен {", ".join(providers)}. Перезапусти GraphSieve для загрузки CUDA DLL.')
 return providers


def _project_root() -> Path:
 # modules.py -> services -> app -> backend -> project root
 return Path(__file__).resolve().parents[3]

def _uv_executable() -> str | None:
 candidates = [
  Path(os.environ.get('ROSH_UV_EXE', '')) if os.environ.get('ROSH_UV_EXE') else None,
  _project_root()/'.runtime'/'tools'/'uv.exe',
  _project_root()/'.runtime'/'tools'/'uv',
 ]
 for candidate in candidates:
  if candidate and candidate.is_file(): return str(candidate)
 return shutil.which('uv')

def _run_python_package_manager(action: str, packages: list[str], timeout: int, log=None, index_url: str | None = None, force_reinstall: bool = False, python_executable: str | None = None) -> subprocess.CompletedProcess:
 """Manage packages in the selected project venv without assuming pip is bootstrapped."""
 if not packages or any(pkg not in PIP_ALLOWLIST for pkg in packages):
  raise ValueError('Пакет отсутствует в разрешённом списке модулей')
 target_python = python_executable or sys.executable
 # uv's pip-compatible output can announce a multi-gigabyte wheel and then stay silent.
 # For CUDA torch use pip's byte progress + ETA and retain its cache across restarts.
 if action == 'install' and any(pkg.split('=')[0] in ('torch','torchvision','torchaudio') for pkg in packages) and index_url:
  # Always use pip for the PyTorch domain-library set: pip exposes byte-level progress,
  # and resolving torch + torchvision together prevents stale native extensions.
  bootstrap=subprocess.run([target_python,'-m','ensurepip','--upgrade'],capture_output=True,text=True,timeout=300,cwd=str(_project_root()))
  if bootstrap.returncode != 0:
   detail=(bootstrap.stderr or bootstrap.stdout or 'ensurepip недоступен').strip()[-2000:]
   raise RuntimeError(f'Не удалось подготовить pip в окружении проекта: {detail}')
  command=[target_python,'-m','pip','install','--progress-bar','on','--retries','10','--timeout','120','--disable-pip-version-check','--no-input']
  if force_reinstall:
   command.extend(['--force-reinstall','--no-deps'])
  else:
   command.extend(['--upgrade'])
  command.extend(['--index-url',index_url,'--extra-index-url','https://pypi.org/simple'])
  command.extend(packages)
  return _stream_process(command,timeout,log,cwd=str(_project_root())) if log else subprocess.run(command,capture_output=True,text=True,timeout=timeout,cwd=str(_project_root()))
 uv = _uv_executable()
 if uv:
  command = [uv, 'pip', action, '--python', target_python]
  if force_reinstall and action == 'install':
   # uv otherwise considers torch 2.8.0+cpu already satisfied and leaves the CPU wheel in place.
   command.extend(['--reinstall'])
  if index_url: command.extend(['--index-url', index_url])
  if action == 'uninstall': command.append('-y')
  command.extend(packages)
  result = _stream_process(command, timeout, log, cwd=str(_project_root())) if log else subprocess.run(command, capture_output=True, text=True, timeout=timeout, cwd=str(_project_root()))
 else:
  # Fallback for manual/server installs where uv is not present. Bootstrap pip in the
  # already-running venv; never install into the global Python interpreter.
  bootstrap = subprocess.run([target_python, '-m', 'ensurepip', '--upgrade'], capture_output=True, text=True, timeout=300)
  if bootstrap.returncode != 0:
   detail = (bootstrap.stderr or bootstrap.stdout or 'ensurepip недоступен').strip()[-2500:]
   raise RuntimeError(f'Не найден uv и не удалось подготовить pip в проектном venv: {detail}. Запусти УСТАНОВИТЬ.bat для восстановления окружения.')
  command = [target_python, '-m', 'pip', action]
  if force_reinstall and action == 'install':
   command.extend(['--force-reinstall', '--no-cache-dir'])
  if index_url: command.extend(['--index-url', index_url])
  if action == 'uninstall': command.append('-y')
  command.extend(packages)
  result = _stream_process(command, timeout, log, cwd=str(_project_root())) if log else subprocess.run(command, capture_output=True, text=True, timeout=timeout, cwd=str(_project_root()))
 return result

def _stream_process(command, timeout, log=None, cwd=None):
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               encoding='utf-8', errors='replace', bufsize=0, cwd=cwd,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0)
    lines=[]
    timed_out=threading.Event()
    def stop_process():
        if process.poll() is None:
            timed_out.set()
            try: process.kill()
            except OSError: pass
    watchdog=threading.Timer(timeout, stop_process)
    watchdog.daemon=True
    watchdog.start()
    try:
        # pip progress bars use carriage returns; normal logs use newlines.
        # Split on actual control characters to stream byte progress to the UI.
        pending=''
        while True:
            char=process.stdout.read(1)
            if char=='':
                break
            if char in ('\r','\n'):
                line=pending.strip()
                pending=''
                if line:
                    lines.append(line)
                    if log: log(line)
            else:
                pending+=char
        if pending.strip():
            lines.append(pending.strip())
            if log: log(pending.strip())
        code=process.wait()
        if timed_out.is_set():
            message=f'Установка превысила лимит времени {timeout} секунд; процесс остановлен.'
            if log: log(message)
            raise subprocess.TimeoutExpired(command,timeout,output='\n'.join(lines))
        if code != 0 and log:
            log(f'Процесс завершился с кодом {code}.')
    except Exception:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise
    finally:
        watchdog.cancel()
        if process.stdout:
            process.stdout.close()
    output='\n'.join(lines)
    return subprocess.CompletedProcess(command, code, output, '')


class ModuleRegistry:
 def __init__(self):
  self.path=resolve_data_path(settings.data_dir)/'module-registry.json'
  self.path.parent.mkdir(parents=True,exist_ok=True)
  self.install_state_path=self.path.parent/'module-install-state.json'
  self.install_state=self._load_install_state()
  self.install_lock=threading.RLock()
  self._last_ollama_health_error=None
  self.state=self._load()
 def model_path(self,key):
  if key != 'rapidocr_cyrillic':raise ValueError('Unknown local model')
  return resolve_data_path(settings.data_dir)/'models'/'ocr'/'cyrillic_PP-OCRv5_rec_mobile.onnx'
 def model_dictionary_path(self,key):
  if key != 'rapidocr_cyrillic':raise ValueError('Unknown local model')
  return resolve_data_path(settings.data_dir)/'models'/'ocr'/'ppocrv5_cyrillic_dict.txt'
 @staticmethod
 def _sha256_file(path):
  digest=hashlib.sha256()
  with Path(path).open('rb') as source:
   for chunk in iter(lambda:source.read(1024*1024),b''):
    digest.update(chunk)
  return digest.hexdigest()
 def ocr_assets_valid(self):
  """Verify the model and its matching upstream character dictionary as a pair."""
  model=self.model_path('rapidocr_cyrillic')
  dictionary=self.model_dictionary_path('rapidocr_cyrillic')
  try:
   return (
    model.is_file()
    and dictionary.is_file()
    and self._sha256_file(model)==RAPIDOCR_CYRILLIC_MODEL_SHA256
    and self._sha256_file(dictionary)==RAPIDOCR_CYRILLIC_DICT_SHA256
   )
  except OSError:
   return False
 def _load_install_state(self):
  try:return json.loads(self.install_state_path.read_text(encoding='utf-8'))
  except Exception:return {}
 def _save_install_state(self):
  tmp=self.install_state_path.with_suffix('.tmp')
  tmp.write_text(json.dumps(self.install_state,ensure_ascii=False,indent=2),encoding='utf-8')
  tmp.replace(self.install_state_path)
 def _set_install_state(self,key,**updates):
  current=self.install_state.setdefault(key,{'module_id':key,'progress':0,'status':'idle','logs':[]})
  current.update(updates)
  current['updated_at']=__import__('time').time()
  self._save_install_state()
 def _load(self):
  try:return json.loads(self.path.read_text(encoding='utf-8'))
  except Exception:return {'paths':{},'disabled':[],'audio_engine':'faster_whisper','model_modes':{},'ollama_url':getattr(settings,'ollama_url','http://127.0.0.1:11434')}
 def _save(self):
  tmp=self.path.with_suffix('.tmp');tmp.write_text(json.dumps(self.state,ensure_ascii=False,indent=2),encoding='utf-8');tmp.replace(self.path)
 def _module_python(self,key):
  custom=self.state.get('paths',{}).get(key)
  if not custom or key=='vosk': return sys.executable
  candidate=Path(custom).expanduser()
  if candidate.is_dir():
   options=[candidate/'Scripts'/'python.exe',candidate/'bin'/'python',candidate/'python.exe']
   candidate=next((p for p in options if p.is_file()),candidate)
  if candidate.is_file() and candidate.name.lower().startswith('python'): return str(candidate.resolve())
  return sys.executable
 def _python_present(self, names, python_executable=None):
  if not python_executable or python_executable==sys.executable:
   try:
    return all(importlib.util.find_spec(n) is not None for n in names)
   except (ImportError, ModuleNotFoundError, ValueError):
    return False
  probe="import importlib.util,json; print(json.dumps({n: importlib.util.find_spec(n) is not None for n in "+repr(names)+"}))"
  try:
   result=subprocess.run([python_executable,'-c',probe],capture_output=True,text=True,timeout=25)
   values=json.loads(result.stdout.strip().splitlines()[-1]) if result.returncode==0 else {}
   return all(values.get(n,False) for n in names)
  except Exception:return False
 def _check(self,key,meta,deep=False):
  custom=self.state.get('paths',{}).get(key)
  if key=='rapidocr_cuda':
   providers,version=_onnxruntime_providers(self._module_python(key))
   ok='CUDAExecutionProvider' in providers
   detail=f'ONNX Runtime {version or "недоступен"} · '+(', '.join(providers) if providers else 'CUDA provider отсутствует')
   return ok,(self._module_python(key) if ok else ''),detail
  if key=='rapidocr_cyrillic':
   model=self.model_path(key)
   dictionary=self.model_dictionary_path(key)
   installed=model.is_file() and dictionary.is_file()
   return installed,(str(model) if installed else ''),'project-model' if installed else 'missing'
  if key=='adaface_ir101':
   try:
    from app.services.face_adaface import model_status
    status=model_status()
    installed=bool(status.get('installed'))
    detail=f"{status.get('architecture')} · {status.get('size_label')} · SHA-256 {'OK' if installed else 'ожидает проверки'}"
    return installed,(str(__import__('app.services.face_adaface',fromlist=['model_path']).model_path()) if installed else ''),detail
   except Exception as exc:
    return False,'',f'AdaFace status unavailable: {str(exc)[:240]}'
  if meta['kind']=='python':
   python_executable=self._module_python(key)
   ok=self._python_present(meta.get('imports',[]),python_executable)
   if key=='pytorch_cuda':
    # Fast discovery must never launch a second Python interpreter or import CUDA.
    # Package presence is reported immediately; only an explicit deep scan
    # performs the expensive CUDA runtime/device validation.
    if not deep:
     return bool(ok),(python_executable if ok else ''),'python-package' if ok else 'missing'
    try:
     probe=subprocess.run([python_executable,'-c',"import torch,torchvision,json; from torchvision.ops import nms; boxes=torch.tensor([[0.,0.,10.,10.],[1.,1.,9.,9.]]); scores=torch.tensor([0.9,0.8]); cpu_ok=nms(boxes,scores,0.5).tolist()==[0]; available=torch.cuda.is_available(); cuda_ok=False; device=torch.cuda.get_device_name(0) if available else None; cuda=torch.version.cuda;\nif available:\n x=torch.randn((32,32),device='cuda'); torch.cuda.synchronize(); cuda_ok=bool(torch.isfinite(x@x).all().item()) and nms(boxes.cuda(),scores.cuda(),0.5).cpu().tolist()==[0]\nprint(json.dumps({'version':torch.__version__,'torchvision':torchvision.__version__,'cuda':cuda,'available':available,'device':device,'ops_ok':cpu_ok and (not available or cuda_ok)}))"],capture_output=True,text=True,timeout=90)
     if probe.returncode!=0: return False,'',(probe.stderr or 'PyTorch/TorchVision не запускаются или несовместимы')[-500:]
     runtime=json.loads(probe.stdout.strip().splitlines()[-1])
     detail=f"PyTorch {runtime['version']}; TorchVision {runtime['torchvision']}; CUDA {runtime['cuda'] or 'недоступна'}"
     if runtime['available']: detail+=f"; {runtime['device']}"
     elif runtime['cuda'] is None: detail+='; установлена CPU-сборка PyTorch (GPU wheel требуется переустановить)'
     elif runtime['cuda']: detail+='; CUDA wheel есть, но драйвер/runtime не смог открыть устройство'
     return bool(runtime['ops_ok'] and runtime['available']),(python_executable if runtime['ops_ok'] and runtime['available'] else ''),detail + ('; TorchVision native ops OK' if runtime['ops_ok'] else '; TorchVision native ops FAILED')
    except Exception as exc:
     return False,'',f'CUDA runtime недоступен: {str(exc)[:180]}'
   if key=='vosk' and custom and Path(custom).is_dir():return ok,str(Path(custom).resolve()),'custom-model'
   return ok,(python_executable if ok else ''),'python'
  if custom:
   p=Path(custom).expanduser()
   if p.exists():return True,str(p), 'custom'
  binary=meta.get('binary')
  found=shutil.which(binary) if binary else None
  candidates=[]
  if key == 'whisper_cpp':
   candidates.append(_project_root()/'.runtime'/'tools'/'whisper.cpp'/'Release'/'whisper-cli.exe')
   candidates.append(_project_root()/'.runtime'/'tools'/'whisper.cpp'/'whisper-cli.exe')
  if os.name=='nt':
   candidates += [Path(os.environ.get('ProgramFiles','C:/Program Files'))/ 'Tesseract-OCR'/'tesseract.exe',Path(os.environ.get('ProgramFiles','C:/Program Files'))/'ffmpeg'/'bin'/'ffmpeg.exe',Path('C:/ffmpeg/bin')/(binary+'.exe' if binary else '')]
   local=Path(os.environ.get('LOCALAPPDATA',''))
   candidates += [local/'Programs'/'Ollama'/'ollama.exe',local/'Microsoft'/'WinGet'/'Links'/(binary+'.exe' if binary else '')]
  if key=='tesseract' and getattr(settings,'tesseract_cmd','') and Path(settings.tesseract_cmd).is_file():return True,settings.tesseract_cmd,'config'
  if found:return True,found,'PATH'
  for p in candidates:
   if p.is_file() and p.name.lower().startswith(binary.lower()):return True,str(p),'common-path'
  return False,'','missing'
 def scan(self, deep=False):
  items=[]
  for key,meta in MODULES.items():
   ok,path,source=self._check(key,meta,deep=deep)
   connected=False
   connection_error=''
   if key=='ollama':
    configured_url=self.state.get('ollama_url',getattr(settings,'ollama_url','http://127.0.0.1:11434'))
    try:
     configured_url=normalize_ollama_base_url(configured_url)
     connected,connection_error=check_ollama_connection(configured_url,timeout=6.0)
    except Exception as exc:
     connection_error=str(exc)
    if connected:
     ok=True;source='HTTP service';path=configured_url
    if connection_error and connection_error != self._last_ollama_health_error:
     logger.warning('Ollama health-check failed at %s: %s',configured_url,connection_error)
    elif connected and self._last_ollama_health_error:
     logger.info('Ollama health-check recovered at %s',configured_url)
    self._last_ollama_health_error=connection_error or None
   disabled=key in self.state.get('disabled',[])
   item={'id':key,'title':meta['title'],'kind':meta['kind'],'installed':ok,'enabled':ok and not disabled,'path':path,'source':source,'connected':connected,'install_hint':meta.get('install') or f"pip install {meta.get('package','')}",'managed':(meta['kind']=='python' and bool(meta.get('package'))) or bool(meta.get('project_managed')),'removable':bool(meta.get('removable',True)),'external_install':bool(meta.get('external_id')) or bool(meta.get('project_managed'))}
   if key=='ollama':
    item['connection_error']=connection_error
   if key=='siglip':
    try:
     from app.services.siglip import siglip_encoder
     item['siglip_status']=siglip_encoder.status()
    except Exception as exc:
     item['siglip_status']={'enabled':bool(settings.enable_siglip),'ready':False,'error':f'{type(exc).__name__}: {exc}'}
   items.append(item)
  hw=self.hardware(deep=deep)
  try:
   import ctranslate2
   ctranslate2_cuda=int(ctranslate2.get_cuda_device_count())
  except Exception: ctranslate2_cuda=0
  hw['cuda_runtime']={'pytorch_available':bool(next((m['installed'] for m in items if m['id']=='pytorch_cuda'),False)),'ctranslate2_cuda_devices':ctranslate2_cuda,'whisper_cuda_ready':ctranslate2_cuda>0}
  return {'modules':items,'hardware':hw,'installations':self.install_state,'audio_engines':[{'id':'faster_whisper','label':'Faster-Whisper','quality':'Высокое качество, хорошая скорость; рекомендуемый вариант','available':self._python_present(['faster_whisper'])},{'id':'whisperx','label':'WhisperX','quality':'Выравнивание слов и диаризация; тяжелее','available':self._python_present(['whisperx'])},{'id':'whisper_cpp','label':'whisper.cpp','quality':'Низкие требования, CPU/GPU сборки','available':self._check('whisper_cpp',MODULES['whisper_cpp'])[0]},{'id':'vosk','label':'Vosk','quality':'Лёгкий офлайн-движок, нужны языковые модели','available':self._python_present(['vosk'])},{'id':'sherpa_onnx','label':'sherpa-onnx','quality':'ONNX streaming; интеграция backend ещё не включена','available':self._python_present(['sherpa_onnx'])}],'audio_engine':self.state.get('audio_engine','faster_whisper'),'ollama_url':self.state.get('ollama_url',getattr(settings,'ollama_url','http://127.0.0.1:11434'))}
 def is_enabled(self,key):
  if key not in MODULES or key in self.state.get('disabled',[]):return False
  ok,_,_=self._check(key,MODULES[key])
  return ok
 def binary_path(self,key,fallback=None):
  custom=self.state.get('paths',{}).get(key)
  if custom and Path(custom).is_file():return str(Path(custom).resolve())
  meta=MODULES.get(key,{})
  ok,found,_=self._check(key,meta) if meta else (False,'','missing')
  if ok and found and Path(found).is_file():return found
  return shutil.which(meta.get('binary') or '') or fallback or meta.get('binary') or key
 def hardware(self,deep=False):
  result={'cpu_count':os.cpu_count() or 2,'ram_gb':None,'gpu':'unknown','vram_mb':0}
  try:
   import psutil;result['ram_gb']=round(psutil.virtual_memory().total/1024**3,1)
  except Exception:pass
  try:
   p=subprocess.run(['nvidia-smi','--query-gpu=name,memory.total','--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=2)
   if p.returncode==0:
    line=p.stdout.strip().splitlines()[0].split(',');result['gpu']=line[0].strip();result['vram_mb']=int(line[1].strip())
  except Exception:pass
  if deep:
   try:
    probe=subprocess.run([sys.executable,'-c',"import torch,json; print(json.dumps({'version':torch.__version__,'cuda_available':torch.cuda.is_available(),'cuda_version':torch.version.cuda,'device':torch.cuda.get_device_name(0) if torch.cuda.is_available() else None}))"],capture_output=True,text=True,timeout=45)
    result['pytorch']=json.loads(probe.stdout.strip().splitlines()[-1]) if probe.returncode==0 and probe.stdout.strip() else {'installed':False,'version':None,'cuda_available':False,'cuda_version':None,'device':None}
    result['pytorch']['installed']=bool(probe.returncode==0)
   except Exception: result['pytorch']={'installed':False,'version':None,'cuda_available':False,'cuda_version':None,'device':None}
  else:
   result['pytorch']={'installed':importlib.util.find_spec('torch') is not None,'version':None,'cuda_available':None,'cuda_version':None,'device':None,'verification':'deep-scan-required'}
  vram=result['vram_mb'];ram=result['ram_gb'] or 8
  result['recommendations']={'vision':'qwen2.5vl:3b' if vram<8000 else 'qwen2.5vl:7b','text':'qwen2.5:3b' if ram<16 else 'qwen2.5:7b','siglip_device':'cuda' if vram>=4000 else 'cpu','whisper':'tiny' if ram<8 else 'small' if ram<16 or vram<6000 else 'medium'}
  return result
 def update(self,key, payload):
  if key not in MODULES:raise ValueError('Unknown module')
  if 'path' in payload:
   value=str(payload['path'] or '').strip()
   if value:
    p=Path(value).expanduser()
    if not p.exists():raise ValueError('Указанный путь не существует')
    self.state.setdefault('paths',{})[key]=str(p.resolve())
   else:self.state.setdefault('paths',{}).pop(key,None)
  if 'enabled' in payload:
   disabled=self.state.setdefault('disabled',[])
   if payload['enabled']:
    if key in disabled:disabled.remove(key)
   elif key not in disabled:disabled.append(key)
  if 'url' in payload and key=='ollama':
   url=normalize_ollama_base_url(payload['url'])
   self.state['ollama_url']=url
  if 'audio_engine' in payload:
   allowed={'faster_whisper','whisperx','whisper_cpp','vosk','sherpa_onnx'}
   if payload['audio_engine'] not in allowed:raise ValueError('Unsupported audio engine')
   self.state['audio_engine']=payload['audio_engine']
  self._save();return self.scan()
 def install(self,key,log=None):
  if not self.install_lock.acquire(blocking=False):
   raise RuntimeError('Установка другого модуля уже выполняется. Дождись её завершения.')
  try:
   previous=self.install_state.get(key,{})
   self._set_install_state(key,status='running',progress=0,eta_seconds=None,phase='Подготовка',error='',logs=previous.get('logs',[])[-120:])
   last_state_write=[0.0]
   def tracked_log(message):
    line=str(message)
    current=self.install_state.setdefault(key,{'module_id':key,'logs':[]})
    logs=(current.get('logs') or [])[-119:]+[line]
    import re, time
    updates={'logs':logs,'status':'running','phase':line[:160]}
    match=re.search(r'(\d+(?:\.\d+)?)%',line)
    amount=re.search(r'(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*(B|kB|MB|GB|KiB|MiB|GiB)',line,re.I)
    if match:
     updates['progress']=max(1,min(99,float(match.group(1))))
    elif amount and float(amount.group(2))>0:
     factors={'b':1,'kb':1000,'mb':1000**2,'gb':1000**3,'kib':1024,'mib':1024**2,'gib':1024**3}
     unit=amount.group(3).lower()
     updates['progress']=max(1,min(99,100*float(amount.group(1))*factors[unit]/(float(amount.group(2))*factors[unit])))
    eta=re.search(r'eta\s+([0-9:]+)',line,re.I)
    if eta:
     seconds=0
     for part in eta.group(1).split(':'): seconds=seconds*60+int(part)
     updates['eta_seconds']=seconds
    now=time.monotonic()
    if not match or now-last_state_write[0]>=0.75:
     last_state_write[0]=now
     self._set_install_state(key,**updates)
    if log: log(line)
   result=self._install_impl(key,tracked_log)
   self._set_install_state(key,status='completed',progress=100,eta_seconds=0,phase='Установка завершена',error='')
   return result
  except Exception as exc:
   self._set_install_state(key,status='failed',error=str(exc)[:2000],phase='Ошибка установки')
   raise
  finally:
   self.install_lock.release()
 def resume_interrupted_install(self,log=None):
  pending=[key for key,value in self.install_state.items() if value.get('status') in {'running','interrupted'}]
  for key in pending:
   if key not in MODULES: continue
   if log: log(key,'Обнаружена незавершённая установка. Возобновляю её; готовые пакеты будут взяты из локального кэша.')
   try:self.install(key,lambda line: log(key,line) if log else None)
   except Exception as exc:
    if log: log(key,f'Автоматическое восстановление не удалось: {exc}')
 def _install_impl(self,key,log=None):
  meta=MODULES.get(key)
  if not meta:raise ValueError('Unknown module')
  def say(message):
   if log: log(message)
  if key == 'adaface_ir101':
   target_python=self._module_python(key)
   ci_offline=os.environ.get('CI','').lower() in {'1','true','yes'}
   if ci_offline:
    from app.services.face_adaface import model_status
    if not model_status().get('installed'):
     raise RuntimeError('CI/offline-режим запрещает скачивание AdaFace safetensors.')
   if not self._python_present(['safetensors'],target_python):
    if ci_offline:
     raise RuntimeError('CI/offline-режим: safetensors reader не установлен.')
    say('Устанавливаю safetensors reader (без PyTorch и без тренировочной головы)…')
    packages=meta.get('packages') or ['safetensors>=0.4,<1']
    p=_run_python_package_manager('install',packages,900,log,python_executable=target_python)
    if p.returncode:
     raise RuntimeError((p.stdout or p.stderr or 'Не удалось установить safetensors')[-2000:])
   from app.services.face_adaface import ensure_model, model_status
   def report(state):
    downloaded=int(state.get('downloaded_bytes') or 0)
    total=int(state.get('total_bytes') or 0)
    percent=int(state.get('progress') or 0)
    say(f"AdaFace safetensors: {percent}% ({downloaded} / {total} B)")
   ensure_model(on_progress=report,allow_download=not ci_offline)
   status=model_status(force_verify=True)
   if not status.get('installed'):
    raise RuntimeError('AdaFace завершила загрузку, но SHA-256 не подтверждён.')
   if key in self.state.setdefault('disabled',[]): self.state['disabled'].remove(key)
   self._save()
   say(f"AdaFace IR-101 WebFace12M установлен и проверен: {status['size_label']} · SHA-256 OK.")
   return self.scan()
  if key == 'rapidocr_cuda':
   providers=_ensure_onnxruntime_cuda(self._module_python(key),say)
   if 'CUDAExecutionProvider' not in providers:
    raise RuntimeError('ONNX Runtime GPU backend не прошёл проверку CUDAExecutionProvider.')
   if key in self.state.setdefault('disabled',[]): self.state['disabled'].remove(key)
   self._save()
   return self.scan()
  if key == 'rapidocr_cyrillic':
   model_path=self.model_path(key)
   dictionary_path=self.model_dictionary_path(key)
   model_path.parent.mkdir(parents=True,exist_ok=True)
   assets=[
    ('модель',model_path,RAPIDOCR_CYRILLIC_MODEL_URL,RAPIDOCR_CYRILLIC_MODEL_SHA256,100*1024*1024),
    ('словарь',dictionary_path,RAPIDOCR_CYRILLIC_DICT_URL,RAPIDOCR_CYRILLIC_DICT_SHA256,2*1024*1024),
   ]
   for label,target,url,expected,max_size in assets:
    if target.is_file() and self._sha256_file(target)==expected:
     say(f'OCR {label} уже установлен и проверен по SHA-256.')
     continue
    if target.is_file():
     say(f'Найден OCR {label} с неверной контрольной суммой; заменяю официальным файлом.')
     target.unlink(missing_ok=True)
    partial=target.with_suffix(target.suffix+'.part')
    partial.unlink(missing_ok=True)
    say(f'Скачиваю официальный OCR {label}…')
    request=urllib.request.Request(url,headers={'User-Agent':'GraphSieve'})
    try:
     with urllib.request.urlopen(request,timeout=60) as response, partial.open('wb') as output:
      total=int(response.headers.get('Content-Length') or 0)
      if total>max_size:
       raise RuntimeError(f'Размер OCR {label} превышает допустимый лимит {max_size//1024//1024} МБ.')
      done=0
      while True:
       chunk=response.read(1024*1024)
       if not chunk:break
       output.write(chunk);done+=len(chunk)
       if done>max_size:
        raise RuntimeError(f'Загрузка OCR {label} превысила допустимый лимит {max_size//1024//1024} МБ.')
       if label=='модель' and total and log:
        say(f'Загрузка OCR-модели: {done*100//total}% ({done//1048576} / {max(1,total//1048576)} МБ)')
     digest=self._sha256_file(partial)
     if digest!=expected:
      raise RuntimeError(f'SHA-256 OCR {label} не совпал: {digest}')
     minimum_size=1024*1024 if label=='модель' else 128
     if partial.stat().st_size<minimum_size:
      raise RuntimeError(f'Скачанный OCR {label} слишком мал и повреждён.')
     os.replace(partial,target)
     say(f'OCR {label} установлен: {target} · SHA-256 подтверждён.')
    except Exception:
     partial.unlink(missing_ok=True)
     raise
   for legacy_name in ('cyrillic_PP-OCRv3_rec_mobile.onnx', 'cyrillic_dict.txt'):
    try: (model_path.parent / legacy_name).unlink(missing_ok=True)
    except OSError as exc: say(f'Не удалось удалить устаревший OCR-файл {legacy_name}: {exc}')
   say('Кириллическая модель RapidOCR PP-OCRv5 и соответствующий словарь готовы.')
   return self.scan()
  if key == 'whisper_cpp':
   if os.name != 'nt': raise ValueError('Автоматическая установка whisper.cpp сейчас поддерживается только в Windows x64.')
   tools_dir=_project_root()/'.runtime'/'tools'/'whisper.cpp'; tools_dir.mkdir(parents=True,exist_ok=True)
   say('Получаю список официальных Windows-сборок whisper.cpp с GitHub…')
   req=urllib.request.Request('https://api.github.com/repos/ggml-org/whisper.cpp/releases?per_page=30',headers={'User-Agent':'RoSH-Memory'})
   with urllib.request.urlopen(req,timeout=30) as response: releases=json.loads(response.read().decode('utf-8'))
   asset=None
   for release in releases:
    for candidate in release.get('assets',[]):
     if candidate.get('name')=='whisper-bin-x64.zip': asset=candidate; break
    if asset: break
   if not asset: raise RuntimeError('GitHub не вернул готовый архив whisper-bin-x64.zip. Установи вручную из официальных Releases.')
   archive=_project_root()/'.runtime'/'downloads'/'whisper-bin-x64.zip'; archive.parent.mkdir(parents=True,exist_ok=True)
   say(f"Найдена сборка {asset.get('name')} ({asset.get('size',0)//1024//1024} МБ). Скачиваю…")
   url=asset.get('browser_download_url')
   with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'RoSH-Memory'}),timeout=60) as response, archive.open('wb') as out:
    total=int(response.headers.get('Content-Length') or asset.get('size') or 0); done=0
    while True:
     chunk=response.read(1024*1024)
     if not chunk: break
     out.write(chunk); done+=len(chunk)
     if total and log: log(f'Загрузка whisper.cpp: {done*100//total}% ({done//1048576} / {total//1048576} МБ)')
   digest=hashlib.sha256(archive.read_bytes()).hexdigest()
   if asset.get('digest','').startswith('sha256:') and digest != asset['digest'].split(':',1)[1]:
    archive.unlink(missing_ok=True); raise RuntimeError('SHA-256 архива не совпал с контрольной суммой GitHub.')
   say('Проверяю и распаковываю архив в .runtime/tools/whisper.cpp…')
   staging=tools_dir/'_extract'; shutil.rmtree(staging,ignore_errors=True); staging.mkdir(parents=True,exist_ok=True)
   with zipfile.ZipFile(archive) as zf:
    for item in zf.infolist():
     target=(staging/item.filename).resolve()
     if os.path.commonpath([str(staging.resolve()),str(target)]) != str(staging.resolve()): raise RuntimeError('Архив содержит небезопасный путь.')
    zf.extractall(staging)
   exe=next(staging.rglob('whisper-cli.exe'),None)
   if not exe: raise RuntimeError('В архиве не найден whisper-cli.exe.')
   payload=exe.parent
   for child in payload.iterdir():
    dest=tools_dir/child.name
    if dest.is_dir(): shutil.rmtree(dest)
    elif dest.exists(): dest.unlink()
    if child.is_dir(): shutil.copytree(child,dest)
    else: shutil.copy2(child,dest)
   shutil.rmtree(staging,ignore_errors=True); archive.unlink(missing_ok=True)
   self.state.setdefault('paths',{})['whisper_cpp']=str(tools_dir/'whisper-cli.exe')
   self.state.setdefault('disabled',[]).remove(key) if key in self.state.setdefault('disabled',[]) else None
   self._save(); say('whisper.cpp установлен локально в каталоге проекта. GGML-модель нужно выбрать отдельно.')
   return self.scan()
  if key == 'pytorch_cuda':
   target_python=self._module_python(key)
   torch_probe_code="import json,torch,torchvision,torchaudio; available=torch.cuda.is_available(); device=torch.cuda.get_device_name(0) if available else None; test=False\\nif available:\\n x=torch.randn((32,32),device='cuda'); torch.cuda.synchronize(); test=bool(torch.isfinite(x).all().item())\\nprint(json.dumps({'version':torch.__version__,'torchvision':torchvision.__version__,'torchaudio':torchaudio.__version__,'cuda':torch.version.cuda,'available':available,'device':device,'operation_test':test}))"
   try:
    torch_probe=subprocess.run([target_python,'-c',torch_probe_code],capture_output=True,text=True,timeout=60,cwd=str(_project_root()))
    torch_runtime=json.loads(torch_probe.stdout.strip().splitlines()[-1]) if torch_probe.returncode==0 and torch_probe.stdout.strip() else None
   except Exception:
    torch_runtime=None
   probe_code="import json, torch, torchvision, torchaudio; from torchvision.ops import nms; boxes=torch.tensor([[0.,0.,10.,10.],[1.,1.,9.,9.]]); scores=torch.tensor([0.9,0.8]); cpu_nms=nms(boxes,scores,0.5).tolist(); available=torch.cuda.is_available(); device=torch.cuda.get_device_name(0) if available else None; capability=torch.cuda.get_device_capability(0) if available else None; cuda_test=False\nif available:\n x=torch.randn((32,32),device='cuda'); y=x@x; torch.cuda.synchronize(); cuda_test=bool(torch.isfinite(y).all().item()); cuda_nms=nms(boxes.cuda(),scores.cuda(),0.5).cpu().tolist()\nprint(json.dumps({'version':torch.__version__,'torchvision':torchvision.__version__,'torchaudio':torchaudio.__version__,'cuda':torch.version.cuda,'available':available,'device':device,'capability':capability,'operation_test':bool(cpu_nms==[0] and (not available or (cuda_test and cuda_nms==[0])))}))"
   try:
    probe=subprocess.run([target_python,'-c',probe_code],capture_output=True,text=True,timeout=60,cwd=str(_project_root()))
    runtime=json.loads(probe.stdout.strip().splitlines()[-1]) if probe.returncode==0 and probe.stdout.strip() else None
   except Exception:
    runtime=None
   nvidia_smi=shutil.which('nvidia-smi')
   if not nvidia_smi:
    for candidate in [Path(os.environ.get('ProgramFiles',r'C:\\Program Files'))/'NVIDIA Corporation'/'NVSMI'/'nvidia-smi.exe',Path(r'C:\\Windows\\System32\\nvidia-smi.exe')]:
     if candidate.is_file():
      nvidia_smi=str(candidate); break
   gpu_info=''
   if nvidia_smi:
    try:
     driver=subprocess.run([nvidia_smi,'--query-gpu=name,driver_version,memory.total','--format=csv,noheader'],capture_output=True,text=True,timeout=15)
     if driver.returncode==0 and driver.stdout.strip(): gpu_info=driver.stdout.strip().splitlines()[0]
    except Exception: pass
   if not gpu_info and torch_runtime and torch_runtime.get('cuda') and torch_runtime.get('available') and torch_runtime.get('operation_test'):
    gpu_info=str(runtime.get('device') or 'NVIDIA GPU')+' (подтверждена рабочим CUDA runtime PyTorch)'
   if not gpu_info:
    say('Совместимая NVIDIA CUDA-видеокарта не обнаружена. Подготавливаю CPU backend и проверяю обе библиотеки.')
    if runtime and runtime.get('cuda') is None and runtime.get('operation_test'):
     say(f"Уже установлена рабочая CPU-пара PyTorch {runtime.get('version')} + TorchVision {runtime.get('torchvision')}; переустановка не нужна.")
    elif torch_runtime and torch_runtime.get('cuda') is None:
     say('PyTorch CPU работает, но TorchVision не проходит импорт/проверку. Переустанавливаю только TorchVision, не скачивая заново PyTorch.')
     repair=_run_python_package_manager('install',_pytorch_install_packages(target_python),3600,log,index_url=meta['cpu_index_url'],force_reinstall=False,python_executable=target_python)
     repaired=subprocess.run([target_python,'-c',probe_code],capture_output=True,text=True,timeout=90,cwd=str(_project_root())) if repair.returncode==0 else None
     try: repaired_runtime=json.loads(repaired.stdout.strip().splitlines()[-1]) if repaired and repaired.returncode==0 and repaired.stdout.strip() else None
     except Exception: repaired_runtime=None
     if not repaired_runtime or repaired_runtime.get('cuda') is not None or not repaired_runtime.get('operation_test'):
      say('Отдельное восстановление TorchVision не помогло. Переустанавливаю совместимую CPU-пару целиком.')
      p=_run_python_package_manager('install',_pytorch_install_packages(target_python),3600,log,index_url=meta['cpu_index_url'],force_reinstall=False,python_executable=target_python)
      if p.returncode: raise RuntimeError((p.stdout or p.stderr or 'Не удалось восстановить CPU-пару PyTorch/TorchVision')[-3000:])
    else:
     p=_run_python_package_manager('install',_pytorch_install_packages(target_python),3600,log,index_url=meta['cpu_index_url'],force_reinstall=False,python_executable=target_python)
     if p.returncode: raise RuntimeError((p.stdout or p.stderr or 'Не удалось подготовить CPU-сборку PyTorch')[-3000:])
    if key in self.state.setdefault('disabled',[]): self.state['disabled'].remove(key)
    self.state['compute_backend']={'kind':'cpu','reason':'NVIDIA CUDA device unavailable'}
    self._save(); say('PyTorch CPU готов. GPU-ускорение для этого backend недоступно; CPU-режим сохранён.')
    return self.scan()
   say('Обнаружена NVIDIA: '+gpu_info)
   if (not runtime or not runtime.get('operation_test')) and torch_runtime and torch_runtime.get('cuda') and torch_runtime.get('available') and torch_runtime.get('operation_test'):
    say('CUDA PyTorch уже работает. Восстанавливаю только TorchVision, чтобы не скачивать повторно гигабайты PyTorch.')
    repair=_run_python_package_manager('install',_pytorch_install_packages(target_python),3600,log,index_url=meta['cuda_index_url'],force_reinstall=False,python_executable=target_python)
    repaired=subprocess.run([target_python,'-c',probe_code],capture_output=True,text=True,timeout=90,cwd=str(_project_root())) if repair.returncode==0 else None
    try: repaired_runtime=json.loads(repaired.stdout.strip().splitlines()[-1]) if repaired and repaired.returncode==0 and repaired.stdout.strip() else None
    except Exception: repaired_runtime=None
    if repaired_runtime and repaired_runtime.get('cuda') and repaired_runtime.get('available') and repaired_runtime.get('operation_test'):
     self.state['compute_backend']={'kind':'cuda','device':repaired_runtime.get('device'),'capability':repaired_runtime.get('capability'),'cuda':repaired_runtime.get('cuda'),'torch':repaired_runtime.get('version')}
     self._save(); say(f" TorchVision восстановлен: PyTorch {repaired_runtime.get('version')} + TorchVision {repaired_runtime.get('torchvision')}; CUDA работает.")
     return self.scan()
    say('Отдельное восстановление TorchVision не помогло. Перехожу к переустановке совместимой пары.')
   if runtime and runtime.get('cuda') and runtime.get('available') and runtime.get('operation_test'):
    say(f"Подходящая CUDA-сборка уже работает: PyTorch {runtime.get('version')}, CUDA {runtime.get('cuda')}, {runtime.get('device')}. Переустановка не требуется.")
    self.state['compute_backend']={'kind':'cuda','device':runtime.get('device'),'cuda':runtime.get('cuda'),'torch':runtime.get('version')}
    self._save(); return self.scan()
   if runtime and runtime.get('cuda') is None:
    say('Обнаружена CPU-сборка PyTorch. Заменяю её на CUDA wheel, совместимый с NVIDIA-драйвером и RTX-классом видеокарты.')
   else:
    say('Проверяю/обновляю CUDA-сборку PyTorch из официального индекса CUDA 12.6.')
   p=_run_python_package_manager('install',_pytorch_install_packages(target_python),3600,log,index_url=meta['cuda_index_url'],force_reinstall=False,python_executable=target_python)
   if p.returncode:
    say('CUDA wheel установить не удалось. Возвращаю/устанавливаю CPU-сборку PyTorch, чтобы AI-модули продолжили работать.')
    cpu=_run_python_package_manager('install',_pytorch_install_packages(target_python),3600,log,index_url=meta['cpu_index_url'],force_reinstall=False,python_executable=target_python)
    if cpu.returncode: raise RuntimeError('Не удалось установить ни CUDA, ни CPU PyTorch. CUDA: '+(p.stdout or p.stderr or '')[-1200:]+'; CPU: '+(cpu.stdout or cpu.stderr or '')[-1200:])
    self.state['compute_backend']={'kind':'cpu','reason':'CUDA wheel installation failed'}
    self._save(); say('CPU PyTorch восстановлен. CUDA недоступна для этой конфигурации.')
    return self.scan()
   check=subprocess.run([target_python,'-c',probe_code],capture_output=True,text=True,timeout=90,cwd=str(_project_root()))
   try: cuda_runtime=json.loads(check.stdout.strip().splitlines()[-1]) if check.returncode==0 and check.stdout.strip() else None
   except Exception: cuda_runtime=None
   if cuda_runtime:
    say(f"Проверены импорты и версии: torch {cuda_runtime.get('version')}; torchvision {cuda_runtime.get('torchvision')}; torchaudio {cuda_runtime.get('torchaudio')}; CUDA {cuda_runtime.get('cuda') or 'недоступна'}.")
   if not cuda_runtime or not cuda_runtime.get('cuda') or not cuda_runtime.get('available') or not cuda_runtime.get('operation_test'):
    say('CUDA wheel установился, но реальный запуск на видеокарте не прошёл. Переключаю PyTorch на CPU-сборку, чтобы не оставить окружение сломанным.')
    cpu=_run_python_package_manager('install',_pytorch_install_packages(target_python),3600,log,index_url=meta['cpu_index_url'],force_reinstall=False,python_executable=target_python)
    if cpu.returncode: raise RuntimeError('CUDA PyTorch не запустился, а CPU PyTorch не удалось восстановить: '+(cpu.stdout or cpu.stderr or '')[-2500:])
    self.state['compute_backend']={'kind':'cpu','reason':'CUDA runtime/device validation failed'}
    self._save(); say('CPU PyTorch восстановлен. GPU backend для этой видеокарты/драйвера не поддержан текущей сборкой.')
    return self.scan()
   self.state['compute_backend']={'kind':'cuda','device':cuda_runtime.get('device'),'capability':cuda_runtime.get('capability'),'cuda':cuda_runtime.get('cuda'),'torch':cuda_runtime.get('version')}
   if key in self.state.setdefault('disabled',[]): self.state['disabled'].remove(key)
   self._save(); say(f"CUDA PyTorch готов: {cuda_runtime.get('device')} · CUDA {cuda_runtime.get('cuda')}. Перезапусти приложение для применения к уже загруженным моделям.")
   return self.scan()
  if key == 'siglip':
   target_python=self._module_python(key)
   if settings.compute_device_mode in {'gpu','balanced','auto'}:
    say('Подбираю вычислительный backend для SigLIP: CUDA при совместимой NVIDIA, иначе CPU.')
    # Already inside install() and holding install_lock; call the implementation directly.
    self._install_impl('pytorch_cuda',log)
   else:
    probe=subprocess.run([target_python,'-c',"import torch; print(torch.__version__)"],capture_output=True,text=True,timeout=45)
    if probe.returncode!=0:
     say('PyTorch не найден. Устанавливаю CPU-совместимую зависимость для SigLIP.')
     p=_run_python_package_manager('install',['torch','torchvision'],3600,log,index_url=MODULES['pytorch_cuda']['cpu_index_url'],python_executable=target_python)
     if p.returncode: raise RuntimeError((p.stdout or p.stderr or 'Не удалось установить PyTorch')[-3000:])
   packages=MODULES['siglip']['packages']
   say('Устанавливаю Transformers, SentencePiece и Protobuf для SigLIP…')
   p=_run_python_package_manager('install',packages,3600,log,python_executable=self._module_python(key))
   if p.returncode: raise RuntimeError((p.stdout or p.stderr or 'Не удалось установить зависимости SigLIP')[-3000:])
   probe=subprocess.run(
    [target_python,'-c',"import torch, transformers, sentencepiece, google.protobuf; print('SigLIP tokenizer dependencies: OK')"],
    capture_output=True,text=True,timeout=90,cwd=str(_project_root())
   )
   if probe.returncode:
    raise RuntimeError('Зависимости SigLIP установлены, но проверочный импорт не прошёл: '+(probe.stderr or probe.stdout or '')[-2000:])
   say('Проверены импорты: PyTorch, Transformers, SentencePiece и Protobuf.')
   model_name=str(settings.siglip_model)
   say(f'Скачиваю мультиязычную модель SigLIP 2: {model_name}…')
   download_code=(
    "from huggingface_hub import snapshot_download; "
    f"model_name={model_name!r}; "
    "path=snapshot_download(repo_id=model_name); "
    "from transformers import AutoProcessor; "
    "AutoProcessor.from_pretrained(model_name); "
    "print('SIGLIP_MODEL_DOWNLOAD_OK', model_name, path)"
   )
   downloaded=_stream_process(
    [target_python,'-c',download_code],3600,log,cwd=str(_project_root())
   )
   if downloaded.returncode:
    raise RuntimeError(
     f'Зависимости SigLIP установлены, но модель {model_name} не скачалась: '
     + (downloaded.stderr or downloaded.stdout or 'ошибка Hugging Face')[-3000:]
    )
   from app.services.siglip import siglip_encoder
   cache_status=siglip_encoder.status()
   if not cache_status.get('model_cached'):
    raise RuntimeError(f'Загрузка завершилась, но checkpoint {model_name} не найден в кэше Hugging Face.')
   say(f'Checkpoint {model_name} скачан и проверен в кэше Hugging Face.')
   if key in self.state.setdefault('disabled',[]): self.state['disabled'].remove(key)
   self._save()
   return self.scan()
  if meta.get('external_id'):
   if os.name!='nt' or not shutil.which('winget'):raise ValueError('Для установки внешнего приложения нужен Windows Package Manager (winget).')
   say('Запускаю winget. Этот установщик приложения может использовать системный каталог Windows.')
   p=_stream_process(['winget','install','--id',meta['external_id'],'-e','--silent','--accept-package-agreements','--accept-source-agreements'],1800,log,cwd=str(_project_root()))
   if p.returncode != 0:raise RuntimeError((p.stdout or 'winget завершился с ошибкой')[-3000:])
   self.state.setdefault('disabled',[]).remove(key) if key in self.state.setdefault('disabled',[]) else None
   self._save();return self.scan()
  if meta['kind']!='python' or meta.get('package') not in PIP_ALLOWLIST:raise ValueError('Этот модуль нельзя устанавливать через менеджер Python-пакетов')
  packages=meta.get('install_packages') or meta.get('packages') or [meta['package']]
  say(f"Устанавливаю {', '.join(packages)} в виртуальное окружение проекта: {sys.executable}")
  p=_run_python_package_manager('install',packages,3600,log,python_executable=self._module_python(key))
  if p.returncode:raise RuntimeError((p.stdout or 'Менеджер пакетов завершился с ошибкой')[-3000:])
  self.state.setdefault('disabled',[]).remove(key) if key in self.state.setdefault('disabled',[]) else None
  self._save();return self.scan()
 def uninstall(self,key):
  meta=MODULES.get(key)
  if not meta:raise ValueError('Unknown module')
  if key == 'whisper_cpp':
   target=_project_root()/'.runtime'/'tools'/'whisper.cpp'
   shutil.rmtree(target,ignore_errors=True)
   self.state.setdefault('paths',{}).pop('whisper_cpp',None)
   if key not in self.state.setdefault('disabled',[]): self.state['disabled'].append(key)
   self._save(); return self.scan()
  if meta.get('external_id'):
   if os.name!='nt' or not shutil.which('winget'):raise ValueError('Для удаления внешнего приложения нужен winget.')
   p=subprocess.run(['winget','uninstall','--id',meta['external_id'],'-e','--silent','--accept-source-agreements'],capture_output=True,text=True,timeout=900)
   if p.returncode:raise RuntimeError((p.stderr or p.stdout)[-2000:])
   return self.scan()
  if meta['kind']!='python' or meta.get('package') not in PIP_ALLOWLIST or not meta.get('removable',True):raise ValueError('Этот модуль защищён от удаления; его можно отключить.')
  packages=meta.get('packages') or [meta['package']]
  p=_run_python_package_manager('uninstall',packages,900,python_executable=self._module_python(key))
  if p.returncode:raise RuntimeError((p.stderr or p.stdout or 'Менеджер пакетов завершился с ошибкой')[-2000:])
  self.state.setdefault('disabled',[]).append(key);self._save();return self.scan()

module_registry=ModuleRegistry()

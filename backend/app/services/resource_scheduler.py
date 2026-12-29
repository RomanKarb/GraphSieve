# SPDX-License-Identifier: GPL-3.0-only
"""Resource telemetry and adaptive governor for background media work."""
from __future__ import annotations
import os, shutil, subprocess, threading, time
from dataclasses import dataclass
import psutil

@dataclass
class ResourceSnapshot:
    cpu_percent: float
    memory_percent: float
    available_memory_mb: int
    gpu_name: str | None
    gpu_utilization_percent: int | None
    gpu_used_mb: int | None
    gpu_total_mb: int | None
    pressure: str
    compute_device_mode: str

class ResourceScheduler:
    def __init__(self):
        self._lock = threading.RLock()
        self._cache_lock = threading.Lock()
        self._cached: ResourceSnapshot | None = None
        self._cached_at = 0.0
        self._nvidia_smi = self._find_nvidia_smi()

    @staticmethod
    def _find_nvidia_smi() -> str | None:
        found = shutil.which("nvidia-smi")
        if found:
            return found
        candidates = [
            os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "NVIDIA Corporation", "NVSMI", "nvidia-smi.exe"),
            r"C:\Windows\System32\nvidia-smi.exe",
        ]
        return next((p for p in candidates if os.path.isfile(p)), None)

    def snapshot(self, *, force: bool = False) -> ResourceSnapshot:
        # A short cache avoids spawning nvidia-smi and sampling CPU on every UI poll.
        with self._cache_lock:
            now = time.monotonic()
            if not force and self._cached is not None and now - self._cached_at < 1.0:
                return self._cached
            cpu = psutil.cpu_percent(interval=None)
            vm = psutil.virtual_memory()
            name = None
            used = total = utilization = None
            if self._nvidia_smi:
                try:
                    result = subprocess.run(
                        [self._nvidia_smi, "--query-gpu=name,utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
                        capture_output=True, text=True, timeout=2.0, check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        first = result.stdout.strip().splitlines()[0].split(",")
                        name = first[0].strip() or None
                        def parse_metric(value):
                            value = value.strip()
                            return int(value) if value and value.upper() not in {"N/A", "[N/A]"} else None
                        utilization = parse_metric(first[1]) if len(first) > 1 else None
                        used = parse_metric(first[2]) if len(first) > 2 else None
                        total = parse_metric(first[3]) if len(first) > 3 else None
                except Exception:
                    pass
            from app.core.config import settings
            mode = str(getattr(settings, "compute_device_mode", "auto") or "auto")
            pressure = "normal"
            if cpu >= settings.resource_cpu_limit or vm.percent >= settings.resource_memory_limit or (total is not None and used is not None and total-used < settings.resource_gpu_free_mb):
                pressure = "critical"
            elif cpu >= max(40, settings.resource_cpu_limit-16) or vm.percent >= max(60, settings.resource_memory_limit-8) or (total is not None and used is not None and total-used < settings.resource_gpu_free_mb+500):
                pressure = "high"
            elif cpu >= 55 or vm.percent >= 75 or (utilization is not None and utilization >= 95):
                pressure = "moderate"
            self._cached = ResourceSnapshot(
                round(float(cpu), 1), round(float(vm.percent), 1), int(vm.available/1024/1024),
                name, utilization, used, total, pressure, mode
            )
            self._cached_at = now
            return self._cached

    def allow_heavy_task(self, *, low_resource_mode=True) -> tuple[bool, float, dict]:
        snap = self.snapshot()
        if snap.pressure == "critical":
            return False, 4.0, snap.__dict__
        if snap.pressure == "high":
            return (not low_resource_mode), 2.0, snap.__dict__
        if snap.pressure == "moderate":
            return True, 0.8 if low_resource_mode else 0.25, snap.__dict__
        return True, 0.2 if low_resource_mode else 0.03, snap.__dict__

    def allow_cpu_hash_task(self, *, low_resource_mode=True) -> tuple[bool, float, dict]:
        """Gate disk/CPU checksums on CPU and RAM only; GPU VRAM is irrelevant."""
        snap = self.snapshot()
        from app.core.config import settings
        cpu = float(snap.cpu_percent or 0)
        memory = float(snap.memory_percent or 0)
        details = {**snap.__dict__, "resource_class": "cpu_disk"}
        if cpu >= settings.resource_cpu_limit or memory >= settings.resource_memory_limit:
            return False, 4.0, details
        if cpu >= max(40, settings.resource_cpu_limit-16) or memory >= max(60, settings.resource_memory_limit-8):
            return (not low_resource_mode), 2.0, details
        if cpu >= 55 or memory >= 75:
            return True, 0.8 if low_resource_mode else 0.25, details
        return True, 0.2 if low_resource_mode else 0.03, details

    def inference_lock(self):
        return self._lock

scheduler = ResourceScheduler()

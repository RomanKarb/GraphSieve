# SPDX-License-Identifier: GPL-3.0-only
"""Conservative resource governor for background media work."""
from __future__ import annotations
import os, subprocess
from dataclasses import dataclass
import psutil

@dataclass
class ResourceSnapshot:
    cpu_percent: float
    memory_percent: float
    available_memory_mb: int
    gpu_used_mb: int | None
    gpu_total_mb: int | None
    pressure: str

class ResourceScheduler:
    def __init__(self):
        self._lock = __import__('threading').RLock()

    def snapshot(self) -> ResourceSnapshot:
        cpu = psutil.cpu_percent(interval=0.15)
        vm = psutil.virtual_memory()
        used = total = None
        try:
            result = subprocess.run(['nvidia-smi','--query-gpu=memory.used,memory.total','--format=csv,noheader,nounits'], capture_output=True, text=True, timeout=1.5, check=False)
            if result.returncode == 0 and result.stdout.strip():
                first = result.stdout.strip().splitlines()[0].split(',')
                used, total = int(first[0].strip()), int(first[1].strip())
        except Exception:
            pass
        pressure = 'normal'
        from app.core.config import settings
        if cpu >= settings.resource_cpu_limit or vm.percent >= settings.resource_memory_limit or (total and used is not None and total-used < settings.resource_gpu_free_mb): pressure = 'critical'
        elif cpu >= max(40,settings.resource_cpu_limit-16) or vm.percent >= max(60,settings.resource_memory_limit-8) or (total and used is not None and total-used < settings.resource_gpu_free_mb+500): pressure = 'high'
        elif cpu >= 55 or vm.percent >= 75: pressure = 'moderate'
        return ResourceSnapshot(cpu, vm.percent, int(vm.available/1024/1024), used, total, pressure)

    def allow_heavy_task(self, *, low_resource_mode=True) -> tuple[bool, float, dict]:
        snap = self.snapshot()
        if snap.pressure == 'critical':
            return False, 4.0, snap.__dict__
        if snap.pressure == 'high':
            return (not low_resource_mode), 2.0, snap.__dict__
        if snap.pressure == 'moderate':
            return True, 0.8 if low_resource_mode else 0.25, snap.__dict__
        return True, 0.2 if low_resource_mode else 0.03, snap.__dict__

    def inference_lock(self):
        return self._lock

scheduler = ResourceScheduler()

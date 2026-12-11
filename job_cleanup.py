"""按任务清理自有产物；所有目标先校验，再执行文件操作。"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class TaskFiles:
    directories: tuple[Path, ...]
    outputs: tuple[Path, ...]
    batch_root: Path | None
    batch_id: str | None


def _owned(path: Path, root: Path, leaf: str | None = None) -> Path:
    target = path.resolve()
    if root not in target.parents or (leaf and target.name.casefold() != leaf.casefold()):
        raise ValueError("任务产物路径异常，未执行删除")
    return target


def task_files(job_id: str, job: dict[str, Any], data: Path, outputs: Path) -> TaskFiles:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", job_id):
        raise ValueError("任务编号异常，未执行删除")
    jobs_root, uploads_root, outputs_root = (data / 'jobs').resolve(), (data / 'uploads').resolve(), outputs.resolve()
    work = _owned(jobs_root / job_id, jobs_root, job_id)
    if job.get('work_dir') and Path(job['work_dir']).resolve() != work:
        raise ValueError("任务工作目录与编号不一致，未执行删除")
    uploaded = _owned(uploads_root / job_id, uploads_root, job_id)
    candidates = [outputs_root / f'{job_id}.mp4']
    for key in ('result', 'pending_output'):
        if job.get(key):
            candidates.append(Path(job[key]))
    result_paths = tuple(dict.fromkeys(_owned(path, outputs_root) for path in candidates))
    if any(path.exists() and not path.is_file() for path in result_paths):
        raise ValueError("成片路径不是文件，未执行删除")
    batch_id = job.get('batch_id')
    batch_root = None
    if batch_id:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', str(batch_id)):
            raise ValueError("批次编号异常，未执行删除")
        batch_root = _owned(jobs_root / f'batch_{batch_id}', jobs_root, f'batch_{batch_id}')
    return TaskFiles((work, uploaded), result_paths, batch_root, batch_id)


def _remove(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_dir():
        size = 0
        for directory, _dirs, names in os.walk(path, followlinks=False):
            for name in names:
                entry = Path(directory) / name
                if not entry.is_symlink():
                    size += entry.stat().st_size
        shutil.rmtree(path)
    else:
        size = path.stat().st_size
        path.unlink()
    return size


def remove_private_files(files: TaskFiles) -> int:
    return sum(_remove(path) for path in files.directories)


def remove_shared_files(files: TaskFiles, other_jobs: list[dict[str, Any]]) -> int:
    """最后一个引用者才清理共享成片/批次资源，避免影响其他任务。"""
    referenced = {Path(job[key]).resolve() for job in other_jobs
                  for key in ('result', 'pending_output') if job.get(key)}
    freed = sum(_remove(path) for path in files.outputs if path not in referenced)
    if files.batch_root and not any(job.get('batch_id') == files.batch_id for job in other_jobs):
        freed += _remove(files.batch_root)
    return freed

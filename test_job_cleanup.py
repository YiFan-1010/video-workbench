"""删除的真实文件操作只在临时目录进行，验证范围、共享资源和失败恢复。"""
import ast
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
import job_cleanup

ROOT = Path(__file__).resolve().parent


class JobCleanupTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.data, self.outputs = self.root / 'data', self.root / 'data/outputs'
        self.outputs.mkdir(parents=True)
        self.jobs, self.snapshots = {}, []
        def persist():
            saved = json.loads(json.dumps(self.jobs))
            self.snapshots.append(saved)
            (self.root / 'state.json').write_text(json.dumps(saved), encoding='utf-8')
            return True
        self.ns = {'Any': object, 'Path': Path, 'job_cleanup': job_cleanup, 'JOBS': self.jobs,
                   'DATA': self.data, 'OUTPUTS': self.outputs, 'JOB_LOCK': threading.Lock(),
                   'DELETING_JOBS': set(), '_persist_jobs_locked': persist, 'HTTPException': HTTPException}
        source = ast.parse((ROOT / 'server.py').read_text(encoding='utf-8'))
        names = {'delete_job', 'delete_jobs', 'validate_video_names', 'validate_batch_count',
                 '_run_delete_helper', '_clean_child_env'}
        nodes = [node for node in source.body if isinstance(node, ast.FunctionDef) and node.name in names]
        for node in nodes: node.decorator_list = []
        # 删除走干净子进程，需要把脚本常量一并注入，否则 _run_delete_helper 取不到。
        helper = next((ast.literal_eval(node.value) for node in source.body
                       if isinstance(node, ast.Assign)
                       and any(getattr(target, 'id', None) == '_DELETE_HELPER' for target in node.targets)), '')
        self.ns.update({'UploadFile': object, 're': __import__('re'), 'os': os, 'sys': sys,
                        'subprocess': subprocess, 'json': json, '_DELETE_HELPER': helper})
        exec(compile(ast.Module(body=nodes, type_ignores=[]), 'server.py', 'exec'), self.ns)

    def add_job(self, key, status='done', batch=None):
        work = self.data / 'jobs' / key
        (work / 'inputs').mkdir(parents=True)
        (work / 'norm').mkdir()
        for name in ('inputs/video.mp4', 'inputs/script.txt', 'norm/normalized.mp4', 'voice.wav', 'final.srt', 'captioned.mp4', 'words.json'):
            (work / name).write_bytes(b'generated asset')
        uploaded = self.data / 'uploads' / key
        uploaded.mkdir(parents=True)
        (uploaded / 'copy.mp4').write_bytes(b'uploaded')
        output = self.outputs / f'{key}.mp4'
        output.write_bytes(b'final video')
        job = {'id': key, 'status': status, 'work_dir': str(work), 'result': str(output), 'created_at': 1}
        if batch: job['batch_id'] = batch
        self.jobs[key] = job
        return job

    def test_removes_output_uploads_all_intermediates_and_persisted_record(self):
        job = self.add_job('one')
        original = self.root / 'original.mp4'; original.write_bytes(b'original')
        job['music'] = str(original)
        for index in range(64): (Path(job['work_dir']) / f'extra-{index}.json').write_text('{}')
        result = self.ns['delete_job']('one')
        self.assertGreater(result['freed_bytes'], 0)
        self.assertFalse(Path(job['work_dir']).exists())
        self.assertFalse(Path(job['result']).exists())
        self.assertFalse((self.data / 'uploads/one').exists())
        self.assertNotIn('one', json.loads((self.root / 'state.json').read_text()))
        self.assertEqual(original.read_bytes(), b'original')

    def test_running_and_queued_tasks_are_preserved(self):
        for state in ('queued', 'running'):
            job = self.add_job(state, status=state)
            with self.assertRaises(HTTPException) as error: self.ns['delete_job'](state)
            self.assertEqual(error.exception.status_code, 409)
            self.assertTrue(Path(job['result']).is_file())

    def test_external_work_or_output_and_output_root_are_rejected_before_deleting(self):
        for key, field, value in [('outside-output', 'result', self.root / 'original.mp4'),
                                  ('outside-work', 'work_dir', self.root), ('output-root', 'result', self.outputs)]:
            job = self.add_job(key)
            original_work = Path(job['work_dir'])
            job[field] = str(value)
            with self.assertRaises(HTTPException): self.ns['delete_job'](key)
            self.assertTrue(original_work.is_dir())
        self.assertFalse(self.snapshots)

    def test_batch_resources_and_legacy_shared_output_survive_until_last_job(self):
        first, second = self.add_job('first', batch='batch-a'), self.add_job('second', batch='batch-a')
        shared = self.outputs / 'legacy-group.mp4'; shared.write_bytes(b'shared')
        first['result'] = second['result'] = str(shared)
        batch = self.data / 'jobs/batch_batch-a'; batch.mkdir()
        (batch / 'music.mp3').write_bytes(b'music'); (batch / 'scripts.json').write_bytes(b'script')
        self.ns['delete_job']('first')
        self.assertTrue(shared.is_file()); self.assertTrue(batch.is_dir())
        self.assertTrue(Path(second['work_dir']).is_dir())
        self.ns['delete_job']('second')
        self.assertFalse(shared.exists()); self.assertFalse(batch.exists())
        self.assertFalse(list(self.outputs.iterdir()))

    def test_failed_partial_output_is_deleted_even_if_result_was_never_registered(self):
        job = self.add_job('partial', status='error'); job['result'] = None
        self.ns['delete_job']('partial')
        self.assertFalse((self.outputs / 'partial.mp4').exists())

    def test_file_failure_keeps_record_and_allows_retry(self):
        job = self.add_job('locked')
        # 删除已改为子进程执行，失败以 failed 列表回传，不再从 job_cleanup 抛异常。
        original = self.ns['_run_delete_helper']
        self.ns['_run_delete_helper'] = lambda targets: {'removed': 0, 'freed_bytes': 0, 'failed': ['locked（PermissionError）']}
        try:
            with self.assertRaises(HTTPException): self.ns['delete_job']('locked')
        finally:
            self.ns['_run_delete_helper'] = original
        self.assertIn('locked', self.jobs); self.assertIn('delete_error', job)
        self.assertNotIn('deleting', job); self.assertFalse(self.ns['DELETING_JOBS'])
        self.ns['delete_job']('locked'); self.assertNotIn('locked', self.jobs)

    def test_state_write_failure_does_not_delete_files(self):
        job = self.add_job('persist-failed'); self.ns['_persist_jobs_locked'] = lambda: False
        with self.assertRaises(HTTPException): self.ns['delete_job']('persist-failed')
        self.assertTrue(Path(job['result']).exists()); self.assertTrue(Path(job['work_dir']).exists())
        self.assertFalse(self.ns['DELETING_JOBS'])

    def test_state_failure_after_cleanup_keeps_a_retryable_record(self):
        self.add_job('retry-state')
        original_persist = self.ns['_persist_jobs_locked']
        calls = 0
        def persist():
            nonlocal calls
            calls += 1
            return False if calls == 2 else original_persist()
        self.ns['_persist_jobs_locked'] = persist
        with self.assertRaises(HTTPException): self.ns['delete_job']('retry-state')
        self.assertIn('delete_error', self.jobs['retry-state'])
        self.assertFalse((self.outputs / 'retry-state.mp4').exists())
        self.ns['delete_job']('retry-state')
        self.assertNotIn('retry-state', self.jobs)

    def test_bulk_deletion_reports_active_failures_and_is_idempotent(self):
        self.add_job('finished'); self.add_job('active', status='running')
        result = self.ns['delete_jobs']({'job_ids': ['finished', 'finished', 'active', 'missing']})
        self.assertEqual(result['deleted'], ['finished', 'missing'])
        self.assertEqual(result['failed'][0]['id'], 'active')
        self.assertIn('active', self.jobs)

    def test_names_and_batch_tail_are_checked_before_upload(self):
        with self.assertRaises(HTTPException): self.ns['validate_video_names']([SimpleNamespace(filename='A.mp4'), SimpleNamespace(filename='a.mp4')])
        with self.assertRaises(HTTPException): self.ns['validate_batch_count'](5, 4)
        self.assertEqual(self.ns['validate_batch_count'](6, 4), 2)
        self.assertEqual(self.ns['validate_batch_count'](8, 4), 2)


if __name__ == '__main__': unittest.main()

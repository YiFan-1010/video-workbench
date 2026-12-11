"""处理记录的分页、可下载状态和重启恢复，不接触真实任务。"""
import ast
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.work = Path(self.folder.name)
        video = self.work / 'finished.mp4'
        video.write_bytes(b'video')
        self.jobs = {
            'older': {'id': 'older', 'status': 'done', 'created_at': 100, 'result': str(video),
                      'videos': [str(self.work / '第1段.mp4')], 'cues': [{'text': 'private'}]},
            'latest': {'id': 'latest', 'status': 'running', 'created_at': 300, 'progress': 42},
            'review': {'id': 'review', 'status': 'review', 'created_at': 200},
            'cleared': {'id': 'cleared', 'status': 'done', 'created_at': 150, 'result': str(self.work / 'missing.mp4')},
        }
        self.ns = {'Any': object, 'Path': Path, 'JOBS': self.jobs, 'JOB_LOCK': threading.Lock(),
                   'HTTPException': HTTPException, 'STATE_PATH': self.work / 'state.json',
                   'json': json, 'sys': sys, 'time': SimpleNamespace(time=lambda: 999)}
        names = {'job_record', 'job_download_name', 'job_result_available', 'list_jobs', '_load_jobs'}
        module = ast.parse((ROOT / 'server.py').read_text(encoding='utf-8'))
        nodes = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name in names]
        for node in nodes:
            node.decorator_list = []
        exec(compile(ast.Module(body=nodes, type_ignores=[]), 'server.py', 'exec'), self.ns)

    def test_newest_first_with_pagination_and_complete_counts(self):
        page = self.ns['list_jobs'](offset=0, limit=2)
        self.assertEqual([job['id'] for job in page['jobs']], ['latest', 'review'])
        self.assertEqual(page['total'], 3)
        self.assertEqual(page['counts'], {'total': 3, 'active': 1, 'done': 1, 'review': 1, 'error': 0})
        self.assertEqual([job['id'] for job in self.ns['list_jobs'](offset=2, limit=2)['jobs']], ['older'])

    def test_filters_and_active_task_are_independent_of_current_page(self):
        page = self.ns['list_jobs'](status='done', limit=1)
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['active_job']['id'], 'latest')
        self.assertEqual(self.ns['list_jobs'](status='active')['jobs'][0]['id'], 'latest')
        self.assertEqual(self.ns['list_jobs'](status='error')['jobs'], [])

    def test_missing_output_has_no_download_and_source_names_are_basename_only(self):
        records = {job['id']: job for job in self.ns['list_jobs']()['jobs']}
        self.assertTrue(records['older']['has_result'])
        self.assertNotIn('cleared', records)
        self.assertFalse(records['latest']['has_result'])
        self.assertEqual(records['older']['source_names'], ['第1段.mp4'])
        self.assertNotIn('cues', records['older'])
        self.assertNotIn('work_dir', records['older'])
        self.assertNotIn('videos', records['older'])

    def test_search_names_and_keep_failed_cleanup_visible(self):
        self.jobs['older']['download_name'] = '测试作品.mp4'
        self.assertEqual(self.ns['list_jobs'](q='测试')['jobs'][0]['id'], 'older')
        self.assertEqual(self.ns['list_jobs'](q='第1段')['total'], 1)
        self.assertEqual(self.ns['list_jobs'](q='no-match')['total'], 0)
        self.jobs['cleared']['delete_error'] = '请重试删除'
        self.assertIn('cleared', [job['id'] for job in self.ns['list_jobs']()['jobs']])

    def test_invalid_filter_and_pagination_are_rejected(self):
        for params in ({'offset': -1}, {'limit': 0}, {'limit': 101}, {'status': 'unknown'}):
            with self.subTest(params=params), self.assertRaises(HTTPException) as error:
                self.ns['list_jobs'](**params)
            self.assertEqual(error.exception.status_code, 400)

    def test_empty_records(self):
        self.ns['JOBS'] = {}
        page = self.ns['list_jobs']()
        self.assertEqual(page['jobs'], [])
        self.assertEqual(page['total'], 0)
        self.assertIsNone(page['active_job'])

    def test_cleaned_terminal_records_survive_restart(self):
        jobs = {'past': {'id': 'past', 'status': 'done', 'created_at': 100,
                         'work_dir': str(self.work / 'removed'), 'result': str(self.work / 'gone.mp4'),
                         'download_name': '保留名称.mp4'}}
        self.ns['STATE_PATH'].write_text(json.dumps({'jobs': jobs}, ensure_ascii=False), encoding='utf-8')
        restored = self.ns['_load_jobs']()
        self.assertIn('past', restored)
        self.assertTrue(restored['past']['cleaned'])
        self.assertIsNone(restored['past']['result'])
        self.assertEqual(restored['past']['download_name'], '保留名称.mp4')

    def test_interrupted_or_missing_review_is_a_visible_failed_record(self):
        jobs = {name: {'id': name, 'status': name, 'created_at': 100, 'work_dir': str(self.work / 'gone')}
                for name in ('queued', 'running', 'review')}
        self.ns['STATE_PATH'].write_text(json.dumps({'jobs': jobs}), encoding='utf-8')
        restored = self.ns['_load_jobs']()
        self.assertEqual(set(restored), set(jobs))
        self.assertTrue(all(job['status'] == 'error' for job in restored.values()))
        self.assertEqual(restored['running']['stage'], '已中断')
        self.assertEqual(restored['review']['stage'], '文件已清理')

    def test_interrupted_deletion_is_retained_for_retry(self):
        job = {'id': 'deleting', 'status': 'done', 'created_at': 100, 'deleting': True,
               'work_dir': str(self.work / 'gone'), 'result': str(self.work / 'gone.mp4')}
        self.ns['STATE_PATH'].write_text(json.dumps({'jobs': {'deleting': job}}), encoding='utf-8')
        restored = self.ns['_load_jobs']()
        self.assertNotIn('deleting', restored['deleting'])
        self.assertTrue(restored['deleting']['delete_error'])
        self.ns['JOBS'] = restored
        self.assertTrue(self.ns['list_jobs']()['jobs'][0]['can_delete'])


if __name__ == '__main__':
    unittest.main()

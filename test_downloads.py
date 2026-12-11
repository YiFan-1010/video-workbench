"""下载名称与响应头回归，不导入或修改真实任务。"""
import ast
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import unquote

from fastapi import HTTPException
from fastapi.responses import FileResponse

ROOT = Path(__file__).resolve().parent


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.video = Path(self.folder.name) / 'original.mp4'
        self.video.write_bytes(b'original video bytes')
        jobs = {'done': {'id': 'done', 'status': 'done', 'result': str(self.video)},
                'running': {'id': 'running', 'status': 'running'}}
        self.saved = []
        self.ns = {'Any': object, 'Path': Path, 're': __import__('re'),
                   'HTTPException': HTTPException, 'FileResponse': FileResponse,
                   'JOB_LOCK': threading.Lock(), 'JOBS': jobs,
                   'DELETING_JOBS': set(),
                   '_persist_jobs_locked': lambda: self.saved.append(True)}
        module = ast.parse((ROOT / 'server.py').read_text(encoding='utf-8'))
        names = {'job_download_name', 'job_result_available', 'validate_download_name', 'set_download_name', 'download_result', 'get_job'}
        nodes = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name in names]
        for node in nodes:
            node.decorator_list = []
        exec(compile(ast.Module(body=nodes, type_ignores=[]), 'server.py', 'exec'), self.ns)

    def test_chinese_filename_and_mp4_extension(self):
        validate = self.ns['validate_download_name']
        self.assertEqual(validate('  第1集·最终版  '), '第1集·最终版.mp4')
        self.assertEqual(validate('第1集.MP4'), '第1集.mp4')

    def test_invalid_and_reserved_filenames_are_rejected(self):
        for name in ('', '   ', '.mp4', '..', '../outside', 'a\\b', 'a/b', 'a:b',
                     'a?b', 'a*b', 'a<b', 'a>b', 'a|b', 'a"b', 'a\nb',
                     'trailing.', 'CON', 'con.txt', 'LPT1', None, 123):
            with self.subTest(name=name), self.assertRaises(HTTPException) as error:
                self.ns['validate_download_name'](name)
            self.assertEqual(error.exception.status_code, 400)

    def test_excessively_long_filename_is_rejected(self):
        with self.assertRaises(HTTPException):
            self.ns['validate_download_name']('集' * 100)

    def test_saved_name_is_persisted_and_does_not_rename_the_video(self):
        response = self.ns['set_download_name']('done', {'name': '我的作品'})
        self.assertEqual(response['download_name'], '我的作品.mp4')
        self.assertEqual(self.saved, [True])
        self.assertEqual(self.ns['get_job']('done')['download_name'], '我的作品.mp4')
        self.assertEqual(self.ns['JOBS']['done']['result'], str(self.video))
        self.assertEqual(self.video.read_bytes(), b'original video bytes')
        self.assertEqual(len(list(Path(self.folder.name).iterdir())), 1)

    def test_download_header_uses_the_saved_chinese_name(self):
        self.ns['set_download_name']('done', {'name': '星光·第01集'})
        response = self.ns['download_result']('done')
        header = response.headers['content-disposition']
        self.assertTrue(header.startswith('attachment;'))
        self.assertEqual(unquote(header.split("''", 1)[1]), '星光·第01集.mp4')
        self.assertEqual(response.headers['cache-control'], 'no-store')

    def test_preview_uses_inline_instead_of_forcing_a_download(self):
        self.assertTrue(self.ns['download_result']('done', inline=True).headers['content-disposition'].startswith('inline;'))

    def test_defaults_work_for_single_and_batch_jobs(self):
        default = self.ns['job_download_name']
        self.assertEqual(default({}), '合成视频.mp4')
        self.assertEqual(default({'group_index': 3}), '第03组.mp4')

    def test_removed_output_returns_not_found_instead_of_a_server_error(self):
        for result in (None, str(Path(self.folder.name) / 'absent.mp4')):
            self.ns['JOBS']['done']['result'] = result
            with self.subTest(result=result), self.assertRaises(HTTPException) as error:
                self.ns['download_result']('done')
            self.assertEqual(error.exception.status_code, 404)

    def test_running_missing_and_cleaned_jobs_cannot_be_renamed(self):
        for job_id, code in [('running', 409), ('missing', 404)]:
            with self.subTest(job=job_id), self.assertRaises(HTTPException) as error:
                self.ns['set_download_name'](job_id, {'name': '作品'})
            self.assertEqual(error.exception.status_code, code)
        self.ns['JOBS']['done']['result'] = str(Path(self.folder.name) / 'absent.mp4')
        with self.assertRaises(HTTPException) as error:
            self.ns['set_download_name']('done', {'name': '作品'})
        self.assertEqual(error.exception.status_code, 404)
        self.assertFalse(self.saved)


if __name__ == '__main__':
    unittest.main()

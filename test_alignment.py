"""字幕时间回归：跨行词、漏识对白、静音尾巴与烧录二次改时。"""
import ast
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import alignment

ROOT = Path(__file__).resolve().parent


def server_function(name, **context):
    """单独加载函数，避免导入服务时恢复/修改真实任务。"""
    module = ast.parse((ROOT / 'server.py').read_text(encoding='utf-8'))
    node = next(n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == name)
    namespace = {'Any': object, 'Path': Path, 'alignment': alignment, **context}
    exec(compile(ast.Module(body=[node], type_ignores=[]), 'server.py', 'exec'), namespace)
    return namespace[name]


class TimingTests(unittest.TestCase):
    def test_clip_skip_records_reason_for_review_panel(self):
        cues = [
            {'text': '自带', 'start': 0.0, 'end': 1.0},
            {'text': '需要校对', 'start': 5.0, 'end': 6.0},
        ]
        alignment.mark_skip_by_ranges(cues, [(0.0, 2.0)])
        self.assertTrue(cues[0]['skip'])
        self.assertEqual(cues[0]['skip_reason'], 'clip')
        self.assertNotIn('skip', cues[1])
        self.assertNotIn('skip_reason', cues[1])

    def test_auto_subtitles_follow_words_and_prefer_one_line(self):
        tokens = ["我们", "家的", "事", "轮", "得到", "你", "一个", "外人", "插嘴", "吗"]
        words = [dict(word=token, start=i * .3, end=(i + 1) * .3) for i, token in enumerate(tokens)]
        words.append(dict(word="好。", start=4.5, end=4.9))
        cues = alignment.asr_cues(words, {"line_max_chars": 10, "max_lines": 2, "cue_max_chars": 18})
        self.assertEqual("".join(c["text"] for c in cues), "".join(tokens) + "好。")
        self.assertTrue(all(len(c["text"]) <= 10 for c in cues))
        self.assertTrue(all(c["start"] in {w["start"] for w in words} for c in cues))
        self.assertEqual(cues[-1]["start"], 4.5)

    def test_word_shared_by_two_lines_keeps_the_internal_boundary(self):
        cues, _ = alignment.align_plain_cues(
            [{'text': '爸爸'}, {'text': '妈妈', 'skip': True}],
            [{'word': '爸爸妈妈', 'start': 1.0, 'end': 3.0}])
        self.assertEqual([(c['start'], c['end']) for c in cues], [(1.0, 2.0), (2.0, 3.0)])
        self.assertEqual([c['text'] for c in cues], ['爸爸', '妈妈'])
        self.assertTrue(cues[1]['skip'])

    def test_missed_line_uses_remaining_speech_instead_of_music(self):
        cues, _ = alignment.align_plain_cues(
            [{'text': '爸爸'}, {'text': '怎么了'}, {'text': '妈妈'}],
            [{'word': '爸爸', 'start': 0, 'end': 1},
             {'word': '这', 'start': 4, 'end': 4.4},
             {'word': '妈妈', 'start': 6, 'end': 7}],
            [(1.5, 3.0)])
        self.assertAlmostEqual(cues[1]['start'], 4.0)
        self.assertLessEqual(cues[1]['end'], 4.4)
        self.assertEqual(cues[1]['confidence'], 'low')

    def test_unmatched_tail_lines_get_distinct_times(self):
        cues, _ = alignment.align_plain_cues(
            [{'text': '爸爸'}, {'text': 'XYZ'}, {'text': 'QRS'}],
            [{'word': '爸爸', 'start': 0, 'end': 1}])
        self.assertGreaterEqual(cues[2]['start'], cues[1]['end'])
        self.assertGreaterEqual(cues[2]['end'] - cues[2]['start'], 0.8)

    def test_no_match_has_a_clear_error(self):
        with self.assertRaisesRegex(ValueError, '未能匹配'):
            alignment.align_plain_cues([{'text': 'XYZ'}], [{'word': '爸爸', 'start': 0, 'end': 1}])

    def test_script_retry_repairs_only_the_missing_line(self):
        parsed = [{'text': '爸爸'}, {'text': '怎么了'}, {'text': '妈妈'}]
        words = [{'word': '爸爸', 'start': 0, 'end': 1},
                 {'word': '这', 'start': 4, 'end': 4.4},
                 {'word': '妈妈', 'start': 6, 'end': 7}]
        original, info = alignment.align_plain_cues(parsed, words)
        hinted = [{'word': '爸爸', 'start': 0.2, 'end': 1.2},
                  {'word': '怎么了', 'start': 4, 'end': 5},
                  {'word': '妈妈', 'start': 6.2, 'end': 7.2}]
        cues, report = alignment.refine_with_hinted_words(parsed, original, info, hinted)
        self.assertEqual(cues[0], original[0])
        self.assertEqual(cues[2], original[2])
        self.assertEqual(cues[1]['source'], 'asr_script_retry')
        self.assertEqual(report['matched'], 3)
        self.assertEqual(report['retry_recovered'], 1)

    def test_script_retry_rejects_a_match_outside_neighbouring_dialogue(self):
        parsed = [{'text': '爸爸'}, {'text': '怎么了'}, {'text': '妈妈'}]
        words = [{'word': '爸爸', 'start': 0, 'end': 1},
                 {'word': '这', 'start': 4, 'end': 4.4},
                 {'word': '妈妈', 'start': 6, 'end': 7}]
        original, info = alignment.align_plain_cues(parsed, words)
        hinted = [{'word': '爸爸', 'start': 0, 'end': 1},
                  {'word': '怎么了', 'start': 8, 'end': 9},
                  {'word': '妈妈', 'start': 10, 'end': 11}]
        cues, report = alignment.refine_with_hinted_words(parsed, original, info, hinted)
        self.assertEqual(cues, original)
        self.assertEqual(report['retry_recovered'], 0)

    def test_readability_does_not_borrow_previous_dialogue_time(self):
        source = [{'text': '好', 'start': 0, 'end': 3},
                  {'text': '这句台词说得非常非常快', 'start': 3.2, 'end': 3.4},
                  {'text': '下一句', 'start': 3.5, 'end': 4}]
        cues, _ = alignment.retime_short_cues(source)
        self.assertEqual([c['start'] for c in cues], [0, 3.2, 3.5])
        self.assertEqual(cues[0]['end'], 3)
        self.assertEqual(source[1]['end'], 3.4)

    def test_readability_extension_is_bounded_in_a_long_silence(self):
        cues, changed = alignment.retime_short_cues(
            [{'text': '这句台词不能挂在静音里面', 'start': 1, 'end': 1.2}])
        self.assertLessEqual(cues[0]['end'], 1.32)
        self.assertEqual(changed, 1)

    def test_unchanged_short_line_is_not_counted_as_adjusted(self):
        _, changed = alignment.retime_short_cues(
            [{'text': '怎么办', 'start': 1, 'end': 1.2},
             {'text': '下一句', 'start': 1.2, 'end': 2}])
        self.assertEqual(changed, 0)

    def test_minimum_duration_does_not_push_the_next_speech_anchor(self):
        cues, _ = alignment.repair_cues(
            [{'text': '怎么办', 'start': 1, 'end': 1.26},
             {'text': '不会', 'start': 1.26, 'end': 2}], 3)
        self.assertEqual(cues[1]['start'], 1.26)
        self.assertLessEqual(cues[0]['end'], cues[1]['start'])

    def test_overlap_repair_preserves_the_next_speech_anchor(self):
        cues, _ = alignment.repair_cues(
            [{'text': '上一句', 'start': 1, 'end': 3},
             {'text': '下一句', 'start': 2, 'end': 4}], 5)
        self.assertEqual(cues[1]['start'], 2)
        self.assertEqual(cues[0]['end'], 2)
        self.assertEqual(alignment.repair_cues(cues, 5)[0], cues)

    def test_external_timecodes_skip_readability_retiming(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            script = work / 'script.txt'
            script.write_text('0:01-0:02 爸爸\n0:04-0:05 妈妈\n', encoding='utf-8')
            fn = server_function('build_alignment', CONFIG={},
                write_srt=lambda *a: None, skip_clip_ranges=lambda job: [],
                sync_correct=SimpleNamespace(sync_cues=lambda srt, video, cues, *a: (cues, {})))
            with patch.object(alignment, 'apply_subtitle_lead', side_effect=AssertionError('提前')):
                with patch.object(alignment, 'retime_short_cues', side_effect=AssertionError('延长')):
                    result = fn({'duration': 10, 'script': str(script)}, work / 'joined.mp4', work)
            self.assertEqual([(c['start'], c['end']) for c in result['cues']], [(1, 2), (4, 5)])

    def test_script_pipeline_retries_and_saves_the_hint_without_touching_original_words(self):
        words = [{'word': '爸爸', 'start': 0, 'end': 1},
                 {'word': '这', 'start': 4, 'end': 4.4},
                 {'word': '妈妈', 'start': 6, 'end': 7}]
        hinted = [{'word': '爸爸', 'start': 0, 'end': 1},
                  {'word': '怎么了', 'start': 4, 'end': 5},
                  {'word': '妈妈', 'start': 6, 'end': 7}]
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            script = work / 'script.txt'
            script.write_text('爸爸\n怎么了\n妈妈\n', encoding='utf-8')
            fn = server_function('build_alignment', CONFIG={'asr_model': 'local', 'transition_duration': 0.5},
                write_srt=lambda *a: None, extract_audio=lambda *a: None,
                skip_clip_ranges=lambda job: [],
                sync_correct=SimpleNamespace(skipped_report=lambda *a: {}), json=json)
            with patch.object(alignment, 'transcribe_words', side_effect=[words, hinted]) as transcribe:
                with patch.object(alignment, 'detect_speech_regions', return_value=[]):
                    result = fn({'duration': 10, 'script': str(script)}, work / 'joined.mp4', work)
            self.assertEqual(transcribe.call_count, 2)
            self.assertIn('initial_prompt', transcribe.call_args.kwargs)
            self.assertEqual(result['alignment']['retry_recovered'], 1)
            self.assertEqual(json.loads((work / 'words.json').read_text(encoding='utf-8')), words)
            self.assertEqual(json.loads((work / 'hinted_words.json').read_text(encoding='utf-8')), hinted)

    def test_burn_command_disables_the_tools_default_one_second_hold(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            calls = []
            job = {'work_dir': folder, 'duration': 3,
                   'cues': [{'text': '好', 'start': 1, 'end': 1.4}]}
            config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
            config['verify_render'] = False
            fn = server_function('finalize_job', CONFIG=config, JOBS={'test': job}, OUTPUTS=work,
                update_job=lambda *a, **kw: None, recheck_qc=lambda *a: {'verdict': 'pass'},
                write_srt=lambda *a: None, run_tool=lambda args: calls.append(args) or {},
                verify_burn=lambda *a: {'ok': True}, verify_output=lambda *a: {'ok': True},
                time=SimpleNamespace(time=lambda: 0))
            fn('test')
            self.assertEqual(len(calls), 2)
            caption = calls[0]
            self.assertEqual(caption[caption.index('--min-duration') + 1], '0')

    def test_burn_verification_rejects_hidden_time_extension(self):
        verify = server_function('verify_burn')
        report = verify([{'text': '好'}], {'caption': {'cues_burned': 1, 'extended': 1}})
        self.assertFalse(report['ok'])

    def test_batch_outputs_are_unique_per_job(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
            config['verify_render'] = False
            jobs = {key: {'work_dir': folder, 'duration': 3, 'batch_id': key, 'group_index': 1,
                          'cues': [{'text': '好', 'start': 1, 'end': 1.4}]} for key in ('batch-a', 'batch-b')}
            calls = []
            fn = server_function('finalize_job', CONFIG=config, JOBS=jobs, OUTPUTS=work,
                update_job=lambda *a, **kw: None, recheck_qc=lambda *a: {'verdict': 'pass'},
                write_srt=lambda *a: None, run_tool=lambda args: calls.append(args) or {},
                verify_burn=lambda *a: {'ok': True}, verify_output=lambda *a: {'ok': True},
                time=SimpleNamespace(time=lambda: 0))
            fn('batch-a'); fn('batch-b')
            outputs = [args[args.index('-o') + 1] for args in calls if args[0] == 'audio']
            self.assertEqual(len(set(outputs)), 2)


class PunctuationTests(unittest.TestCase):
    """字幕上屏不带标点，但数字之间的小数点、千分位和连字符必须保留。"""

    def test_punctuation_is_removed(self):
        for source, expected in (
            ('必须免费让你们住。', '必须免费让你们住'),
            ('妈妈。怎么了娜娜！', '妈妈怎么了娜娜'),
            ('你好，世界', '你好世界'),
            ('好 ， 你', '好你'),
            ('（字幕）测试', '字幕测试'),
            ('「引号」测试', '引号测试'),
            ('《书名》', '书名'),
            ('……', ''),
        ):
            self.assertEqual(alignment.strip_display_punctuation(source), expected, source)

    def test_digits_and_english_spacing_survive(self):
        for source, expected in (
            ('Hello, world!', 'Hello world'),
            ('12.5元', '12.5元'),
            ('1,000块', '1,000块'),
            ('8-1段', '8-1段'),
        ):
            self.assertEqual(alignment.strip_display_punctuation(source), expected, source)


class SkipClipNameTests(unittest.TestCase):
    """文件名声明「这一段画面已有字幕」时整段不烧录，规则需前后端一致。"""

    @staticmethod
    def load_rule():
        module = ast.parse((ROOT / 'server.py').read_text(encoding='utf-8'))
        wanted = {'_SKIP_CLIP_MARK', '_SUBTITLE_WORD', '_NO_SUBTITLE_MARK', 'clip_has_own_subtitle'}
        nodes = []
        for node in module.body:
            if isinstance(node, ast.FunctionDef) and node.name in wanted:
                nodes.append(node)
            elif isinstance(node, ast.Assign):
                names = {target.id for target in node.targets if isinstance(target, ast.Name)}
                if names & wanted:
                    nodes.append(node)
        namespace = {'Path': Path, 're': re}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), 'server.py', 'exec'), namespace)
        return namespace['clip_has_own_subtitle']

    def test_shorthand_and_explicit_marks_are_skipped(self):
        rule = self.load_rule()
        for name in ('8-1（字幕）.mp4', '8-1(字幕).mp4', '8-1字幕版.mp4', '8-1-字幕.mp4',
                     '8-1自带字幕.mp4', '8-1已有字幕.mp4', '8-1内嵌字幕.mp4',
                     '8-1[skip].mp4', '8-1(skip).mp4', '8-1【跳过】.mp4', '8-1（跳过）.mp4', '8-1[跳过].mp4'):
            self.assertTrue(rule(name), name)

    def test_negated_and_plain_names_are_still_burned(self):
        rule = self.load_rule()
        for name in ('8-1.mp4', '第1集.mp4', '8-1无字幕.mp4', '8-1（无字幕）.mp4', '8-1去字幕.mp4',
                     '8-1不要字幕.mp4', '8-1未字幕.mp4', '8-1没字幕.mp4', '8-1非字幕.mp4',
                     '8-1去除字幕版.mp4', '8-1无字幕版.mp4'):
            self.assertFalse(rule(name), name)


class PauseSegmentTests(unittest.TestCase):
    """SenseVoice 的 tokens 不带标点，必须靠停顿分句，否则会切出单字字幕。"""

    CONFIG = {"line_max_chars": 10, "max_lines": 1, "cue_max_chars": 18}

    @staticmethod
    def words_from(text, start=0.0, step=0.2, pauses=None):
        """把一段文字按固定间隔铺开；pauses 里写「第几个字之前停多久」。"""
        pauses = pauses or {}
        out, clock = [], start
        for index, char in enumerate(text):
            clock += pauses.get(index, 0.0)
            out.append({"word": char, "start": round(clock, 3), "end": round(clock + step, 3)})
            clock += step
        return out

    def test_no_single_character_cue(self):
        # 末尾 2 字被 3 秒停顿隔开，且与前段合并会超单行上限，无法再并——允许 2 字，
        # 但绝不能出现单字字幕。
        words = self.words_from("必须免费让你们住一辈子", pauses={9: 3.0})
        cues = alignment.asr_cues_by_pause(words, self.CONFIG)
        sizes = [len(alignment.normalize_text(c["text"])) for c in cues]
        self.assertTrue(all(size >= 2 for size in sizes), sizes)

    def test_short_fragment_merges_when_it_fits(self):
        # 停顿后只有 2 字，但合并后仍在一行内，应当并入前一段。
        words = self.words_from("这里要是非要有", pauses={5: 0.6})
        cues = alignment.asr_cues_by_pause(words, self.CONFIG)
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0]["text"], "这里要是非要有")

    def test_never_exceeds_one_line(self):
        words = self.words_from("你说句话呀这是你妈哪有亲妈跟亲儿子收房租的", pauses={5: 1.0, 9: 1.0})
        cues = alignment.asr_cues_by_pause(words, self.CONFIG)
        for cue in cues:
            self.assertLessEqual(len(alignment.normalize_text(cue["text"])), 10, cue["text"])

    def test_cues_never_overlap(self):
        words = self.words_from("必须免费让你们住一辈子我们家的事", pauses={9: 2.0, 14: 1.0})
        cues = alignment.asr_cues_by_pause(words, self.CONFIG)
        for earlier, later in zip(cues, cues[1:]):
            self.assertLessEqual(earlier["end"], later["start"] + 1e-6,
                                 f"{earlier['text']} 与 {later['text']} 重叠")

    def test_every_character_is_kept(self):
        text = "必须免费让你们住一辈子我们家的事轮得到你一个外人"
        words = self.words_from(text, pauses={9: 2.0, 14: 1.5})
        cues = alignment.asr_cues_by_pause(words, self.CONFIG)
        self.assertEqual("".join(c["text"] for c in cues), text)

    def test_long_pause_becomes_a_boundary(self):
        words = self.words_from("这是你妈", pauses={4: 5.0}) + self.words_from("哪有亲妈", start=10.0)
        cues = alignment.asr_cues_by_pause(words, self.CONFIG)
        self.assertEqual([c["text"] for c in cues], ["这是你妈", "哪有亲妈"])

    def test_empty_input_returns_nothing(self):
        self.assertEqual(alignment.asr_cues_by_pause([], self.CONFIG), [])


if __name__ == '__main__':
    unittest.main()

import importlib.util
import json
from pathlib import Path
import tempfile
import urllib.error
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('export_discord_channel', Path(__file__).resolve().parents[1] / 'scripts/export_discord_channel.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

CHANNEL = '1532625331960152124'
BASE = 1578399407047704577


def row(i):
    return {'message_id': str(BASE + i), 'channel_id': CHANNEL, 'guild_id': '1076117621407223829', 'author_id': '123456789012345678', 'thread_id': None, 'reference_id': str(BASE) if i else None, 'created_at': '2026-12-04T00:00:00Z', 'content': 'sample'}


def fake_get(table, params):
    p = dict(params)
    if table == 'message_feed':
        ids = p['message_id'][4:-1].split(',')
        return [{'message_id': mid, 'author_name': 'Sample'} for mid in ids]
    if p['select'] == 'message_id::text':
        return [{'message_id': str(BASE + 4)}]
    conditions = [v for k, v in params if k == 'message_id']
    before = next((int(x[3:]) for x in conditions if x.startswith('lt.')), BASE + 5)
    hi = next(int(x[4:]) for x in conditions if x.startswith('lte.'))
    return [row(i) for i in reversed(range(5)) if BASE + i < before and BASE + i <= hi][:int(p['limit'])]


class ExportTests(unittest.TestCase):
    def test_resume_and_recover_uncheckpointed_partial_write(self):
        with tempfile.TemporaryDirectory() as d, patch.object(mod, 'get_rows', side_effect=fake_get):
            output, checkpoint = Path(d)/'data.jsonl', Path(d)/'state.json'
            first = mod.export(CHANNEL, output, checkpoint, 2, 1)
            self.assertFalse(first['done'])
            self.assertEqual(first['after'], str(BASE + 3))
            with output.open('ab') as f:
                f.write(b'partial crash')
            final = mod.export(CHANNEL, output, checkpoint, 2)
            rows = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual([x['message_id'] for x in rows], [str(BASE + i) for i in reversed(range(5))])
            self.assertTrue(final['done'])
            self.assertEqual(rows[1]['reference_id'], str(BASE))
            self.assertEqual(rows[0]['author_name'], 'Sample')
            self.assertTrue(rows[0]['url'].endswith(str(BASE + 4)))
            self.assertEqual(mod.export(CHANNEL, output, checkpoint, 2)['offset'], output.stat().st_size)

    def test_missing_hydration_fails_before_output_and_can_retry(self):
        def missing(table, params):
            return [] if table == 'message_feed' else fake_get(table, params)
        with tempfile.TemporaryDirectory() as d, patch.object(mod, 'get_rows', side_effect=missing):
            output, checkpoint = Path(d)/'data', Path(d)/'state'
            with self.assertRaisesRegex(ValueError, 'disappeared'):
                mod.export(CHANNEL, output, checkpoint, 2)
            self.assertEqual(output.stat().st_size, 0)
            self.assertIsNone(json.loads(checkpoint.read_text())['after'])

    def test_invalid_ids_and_existing_output_fail_closed(self):
        for value in ('0', '-1', '123.0', '01', str(2**63), 123):
            with self.assertRaises(ValueError):
                mod.snowflake(value)
        with tempfile.TemporaryDirectory() as d, patch.object(mod, 'get_rows', side_effect=fake_get):
            output, checkpoint = Path(d)/'data', Path(d)/'state'
            output.write_text('do not overwrite')
            with self.assertRaises(FileExistsError):
                mod.export(CHANNEL, output, checkpoint)
            self.assertEqual(output.read_text(), 'do not overwrite')

    def test_reject_checkpoint_mismatch_or_short_file(self):
        with tempfile.TemporaryDirectory() as d, patch.object(mod, 'get_rows', side_effect=fake_get):
            output, checkpoint = Path(d)/'data', Path(d)/'state'
            mod.export(CHANNEL, output, checkpoint, 2, 1)
            with self.assertRaisesRegex(ValueError, 'does not match'):
                mod.export('123', output, checkpoint)
            output.write_text('')
            with self.assertRaisesRegex(ValueError, 'shorter'):
                mod.export(CHANNEL, output, checkpoint)

    def test_reject_server_numeric_id_and_out_of_order_page(self):
        with patch.object(mod, 'get_rows', return_value=[dict(row(0), message_id=BASE)]):
            with self.assertRaises(ValueError):
                mod.page(CHANNEL, None, str(BASE + 1), 2)
        with patch.object(mod, 'get_rows', return_value=[row(0), row(1)]):
            with self.assertRaises(ValueError):
                mod.page(CHANNEL, None, str(BASE + 1), 2)

    def test_corrupted_checkpoint_cannot_truncate_output(self):
        with tempfile.TemporaryDirectory() as d, patch.object(mod, 'get_rows', side_effect=fake_get):
            output, checkpoint = Path(d)/'data', Path(d)/'state'
            mod.export(CHANNEL, output, checkpoint, 2, 1)
            original = output.read_bytes()
            state = json.loads(checkpoint.read_text())
            state['offset'] = 0
            checkpoint.write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError, 'cursor and offset'):
                mod.export(CHANNEL, output, checkpoint)
            self.assertEqual(output.read_bytes(), original)
            state['offset'] = len(original)
            state['done'] = 'false'
            checkpoint.write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError, 'status or offset'):
                mod.export(CHANNEL, output, checkpoint)
            self.assertEqual(output.read_bytes(), original)
            state['done'] = False
            state['after'] = str(BASE + 2)
            checkpoint.write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError, 'last committed'):
                mod.export(CHANNEL, output, checkpoint)
            self.assertEqual(output.read_bytes(), original)

    def test_initial_checkpoint_failure_is_recoverable(self):
        with tempfile.TemporaryDirectory() as d, patch.object(mod, 'get_rows', side_effect=fake_get):
            output, checkpoint = Path(d)/'data', Path(d)/'state'
            original = mod.write_state
            calls = 0
            def fail_after_publish(path, state):
                nonlocal calls
                calls += 1
                original(path, state)
                if calls == 1:
                    raise OSError('simulated crash after checkpoint publish')
            with patch.object(mod, 'write_state', side_effect=fail_after_publish):
                with self.assertRaises(OSError):
                    mod.export(CHANNEL, output, checkpoint, 2, 1)
            self.assertTrue(checkpoint.exists())
            self.assertFalse(output.exists())
            self.assertEqual(mod.export(CHANNEL, output, checkpoint, 2, 1)['after'], str(BASE + 3))

    def test_initialization_crash_after_unlink_or_publish_leaves_no_hidden_payload(self):
        for after_publish in (False, True):
            with self.subTest(after_publish=after_publish), tempfile.TemporaryDirectory() as d, patch.object(mod, 'get_rows', side_effect=fake_get):
                output, checkpoint = Path(d)/'data', Path(d)/'state'
                original = mod.write_state
                calls = 0
                def fail_at_second_write(path, state):
                    nonlocal calls
                    calls += 1
                    if calls == 2 and not after_publish:
                        raise OSError('crash before ready checkpoint')
                    original(path, state)
                    if calls == 2 and after_publish:
                        raise OSError('crash after ready checkpoint')
                with patch.object(mod, 'write_state', side_effect=fail_at_second_write):
                    with self.assertRaises(OSError):
                        mod.export(CHANNEL, output, checkpoint, 2, 1)
                self.assertEqual(list(Path(d).glob('.hivemind-output-*')), [])
                self.assertEqual(output.stat().st_nlink, 1)
                mod.export(CHANNEL, output, checkpoint, 2, 1)
                self.assertGreater(output.stat().st_size, 0)
                self.assertEqual(list(Path(d).glob('.hivemind-output-*')), [])
                self.assertEqual(output.stat().st_nlink, 1)

    def test_old_or_wrong_direction_checkpoint_is_rejected(self):
        with tempfile.TemporaryDirectory() as d, patch.object(mod, 'get_rows', side_effect=fake_get):
            output, checkpoint = Path(d)/'data', Path(d)/'state'
            mod.export(CHANNEL, output, checkpoint, 2, 1)
            before = output.read_bytes()
            state = json.loads(checkpoint.read_text())
            state['direction'] = 'asc'
            checkpoint.write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError, 'does not match'):
                mod.export(CHANNEL, output, checkpoint)
            self.assertEqual(output.read_bytes(), before)

    def test_thread_permalink(self):
        value = row(0)
        value['thread_id'] = '555555555555555555'
        with patch.object(mod, 'get_rows', return_value=[{'message_id': value['message_id'], 'author_name': 'Sample'}]):
            result = mod.enrich([value], CHANNEL)[0]
        self.assertIn('/555555555555555555/', result['url'])

    def test_transient_api_failure_retries_then_stops(self):
        failure = urllib.error.HTTPError('https://example.test', 500, 'timeout', {}, None)
        with patch.object(mod.urllib.request, 'urlopen', side_effect=failure) as call, patch.object(mod.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'after 3 attempts'):
                mod.get_rows('message_filters', [])
            self.assertEqual(call.call_count, 3)

    def test_sorted_timeout_only_completes_when_unordered_probe_is_empty(self):
        def make_fake(remaining):
            def fake(table, params):
                if any(k == 'order' for k, _ in params):
                    raise RuntimeError('sorted query timed out')
                return remaining
            return fake
        with patch.object(mod, 'get_rows', side_effect=make_fake([])):
            self.assertEqual(mod.page(CHANNEL, str(BASE + 1), str(BASE + 4), 2), [])
        with patch.object(mod, 'get_rows', side_effect=make_fake([{'message_id': str(BASE)}])):
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                mod.page(CHANNEL, str(BASE + 1), str(BASE + 4), 2)
        with patch.object(mod, 'get_rows', side_effect=RuntimeError('no connection')):
            with self.assertRaisesRegex(RuntimeError, 'no connection'):
                mod.page(CHANNEL, str(BASE + 1), str(BASE + 4), 2)

    def test_empty_channel(self):
        with tempfile.TemporaryDirectory() as d, patch.object(mod, 'get_rows', return_value=[]):
            state = mod.export(CHANNEL, Path(d)/'data', Path(d)/'state')
            self.assertTrue(state['done'])
            self.assertIsNone(state['through'])

if __name__ == '__main__':
    unittest.main()

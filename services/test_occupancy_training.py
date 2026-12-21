"""Damaged archives cannot stall training or expose a partially written profile."""

from datetime import datetime
import importlib.util
import json
from pathlib import Path
import runpy
import tempfile
import types
import sys
import unittest
from unittest.mock import Mock, patch

from utils.occupancy_training import load_training_day, publish_occupancy_patterns


class TrainingFileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'occupancy.json'

    def test_bad_middle_and_truncated_final_records_preserve_good_neighbors(self):
        rows = [{'timestamp': f'2026-11-22-16-0{i}-00', 'states': {}} for i in range(2)]
        self.path.write_text(json.dumps(rows[0]) + '\n{"timestamp": "broken"re{\n'
                             + json.dumps(rows[1]) + '\n{"timestamp":', encoding='utf-8')
        records, skipped = load_training_day(self.path)
        self.assertEqual(records, rows)
        self.assertEqual(skipped, [2, 4])

    def test_invalid_shapes_are_skipped_and_blank_lines_are_ignored(self):
        self.path.write_text('\nnull\n[]\n{}\n{"timestamp":"x","states":false}\n',
                             encoding='utf-8')
        self.assertEqual(load_training_day(self.path), ([], [2, 3, 4, 5]))

    def test_missing_and_unreadable_files_are_not_silently_treated_as_bad_records(self):
        with self.assertRaises(FileNotFoundError):
            load_training_day(self.path)
        with patch('builtins.open', side_effect=PermissionError('unreadable')):
            with self.assertRaises(PermissionError):
                load_training_day(self.path)

    def test_readers_see_previous_complete_profile_during_serialization(self):
        old, new = {'1': {'1': {'0': 0.25}}}, {'1': {'1': {'0': 0.75}}}
        self.path.write_text(json.dumps(old), encoding='utf-8')
        original_dump = json.dump

        def partial_write(data, output, **kwargs):
            output.write('{"incomplete":')
            output.flush()
            self.assertEqual(json.loads(self.path.read_text()), old)
            output.seek(0)
            output.truncate()
            original_dump(data, output, **kwargs)

        with patch('utils.occupancy_training.json.dump', side_effect=partial_write):
            publish_occupancy_patterns(self.path, new)
        self.assertEqual(json.loads(self.path.read_text()), new)
        self.assertEqual(list(self.path.parent.glob('.occupancy-*')), [])

    def test_serialization_failure_preserves_previous_profile_and_removes_temporary(self):
        previous = '{"previous": true}'
        self.path.write_text(previous, encoding='utf-8')
        with self.assertRaises(ValueError):
            publish_occupancy_patterns(self.path, {'invalid': float('nan')})
        self.assertEqual(self.path.read_text(), previous)
        self.assertEqual(list(self.path.parent.glob('.occupancy-*')), [])

    def test_replace_failure_preserves_previous_profile_and_removes_temporary(self):
        previous = '{"previous": true}'
        self.path.write_text(previous, encoding='utf-8')
        with patch('utils.occupancy_training.os.replace', side_effect=OSError('disk error')):
            with self.assertRaises(OSError):
                publish_occupancy_patterns(self.path, {'new': True})
        self.assertEqual(self.path.read_text(), previous)
        self.assertEqual(list(self.path.parent.glob('.occupancy-*')), [])


class CalculatorTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.project = types.ModuleType('utils.project')
        self.project.get_project_root = lambda: self.directory.name
        self.project.get_rooms_info = lambda controlled: {'1': {}, '2': {}}
        self.project.generate_timepoint_info = lambda day: {'day_of_week': day.isoweekday()}
        self.project.get_rooms_occupancy = lambda **kwargs: {
            ts: {'1': False, '2': None} for ts in kwargs['timestamps']}
        self.project.transpose_dict = lambda values: {
            room: {ts: rooms[room] for ts, rooms in values.items()} for room in ('1', '2')}
        self.project.mean_without_none = lambda values, default: (
            sum(v for v in values if v is not None) / sum(v is not None for v in values)
            if any(v is not None for v in values) else default)
        self.project.report = Mock()
        self.project.log = Mock()
        self.project.ModuleException = type('ModuleException', (Exception,), {})
        self.project.ServiceException = Mock()
        self.service_path = Path(__file__).with_name('presence_pattern_calculator.py')
        spec = importlib.util.spec_from_file_location('occupancy_calculator_test', self.service_path)
        self.service = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'utils.project': self.project}):
            spec.loader.exec_module(self.service)
        self.output = Path(self.directory.name) / 'config/scheduling/local_scheduling_files/occupancy.json'
        self.output.parent.mkdir(parents=True)
        self.previous = '{"previous": true}'
        self.output.write_text(self.previous, encoding='utf-8')
        self.record = {'timestamp': '2026-12-20-12-00-00', 'states': {}}

    def test_bad_records_are_logged_and_unknown_hours_remain_unknown(self):
        with patch.object(self.service, 'load_training_day', return_value=([self.record], [960])):
            self.assertEqual(self.service.main(), 0)
        profile = json.loads(self.output.read_text())
        self.assertEqual(profile['1']['1']['0'], 0.0)
        self.assertIsNone(profile['2']['1']['0'])
        summary = self.project.log.call_args.args[0]
        self.assertTrue(summary['success'])
        self.assertEqual(summary['training_records'], 28)
        self.assertEqual(len(summary['skipped_training_records']), 28)
        self.project.ServiceException.assert_not_called()

    def test_missing_and_empty_days_do_not_discard_available_training(self):
        days = [FileNotFoundError('missing'), ([], [1])] + [([self.record], [])] * 26
        with patch.object(self.service, 'load_training_day', side_effect=days):
            self.assertEqual(self.service.main(), 0)
        summary = self.project.log.call_args.args[0]
        self.assertEqual(len(summary['missing_training_days']), 1)
        self.assertEqual(len(summary['empty_training_days']), 1)
        self.assertNotEqual(self.output.read_text(), self.previous)

    def test_all_unknown_training_fails_and_keeps_previous_profile(self):
        self.service.get_rooms_occupancy = lambda **kwargs: {
            ts: {'1': None, '2': None} for ts in kwargs['timestamps']}
        with patch.object(self.service, 'load_training_day', return_value=([self.record], [])):
            self.assertEqual(self.service.main(), 1)
        self.assertEqual(self.output.read_text(), self.previous)
        self.assertFalse(self.project.log.call_args.args[0]['success'])
        self.project.ServiceException.assert_called_once()

    def test_all_missing_training_fails_and_keeps_previous_profile(self):
        with patch.object(self.service, 'load_training_day', side_effect=FileNotFoundError()):
            self.assertEqual(self.service.main(), 1)
        self.assertEqual(self.output.read_text(), self.previous)

    def test_publication_error_fails_and_is_logged(self):
        with patch.object(self.service, 'load_training_day', return_value=([self.record], [])), \
                patch.object(self.service, 'publish_occupancy_patterns', side_effect=OSError('disk full')):
            self.assertEqual(self.service.main(), 1)
        self.assertEqual(self.output.read_text(), self.previous)
        self.assertFalse(self.project.log.call_args.args[0]['success'])

    def test_entrypoint_propagates_failure_to_systemd(self):
        self.project.get_rooms_info = Mock(side_effect=RuntimeError('configuration unavailable'))
        with patch.dict(sys.modules, {'utils.project': self.project}):
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(str(self.service_path), run_name='__main__')
        self.assertEqual(result.exception.code, 1)
        self.assertEqual(self.output.read_text(), self.previous)
        self.assertFalse(self.project.log.call_args.args[0]['success'])


if __name__ == '__main__':
    unittest.main()

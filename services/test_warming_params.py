"""Offline tests for the workbook, the local CSV and schedule invalidation."""
import ast
import csv
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from test_heating_targets import DAY, ROOT, TARGETS, pure_module, request, scheduler_environment


with patch.dict(sys.modules, {'utils': types.ModuleType('utils'), 'utils.heating_targets': TARGETS}):
    WARMING = pure_module('warming_config')


def sheet():
    return [WARMING.SHEET_HEADER[:],
            [1, 'Room one', 10, 14, 21, 100, -2.761, 1, 1.01, '', 'help'],
            [2, 'Room two', 10, 10, 20, 300, 0.036, 1.003, 1.01]]


def read(path):
    with path.open(newline='', encoding='utf-8') as source:
        return list(csv.reader(source))


class WarmingSheetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'warming_params.csv'
        self.rooms = {'1': {}, '2': {}}
        self.original = (b'room_id,a,b,start factor,end factor,tMin,tMax,t_off\n'
                         b'2,300,0.036,1.003,1.01,10,20,10\n1,100,-2.761,1.,1.01,14,21,10\n')
        self.path.write_bytes(self.original)

    def test_room_order_display_name_and_formatting_do_not_trigger_writes(self):
        rows = sheet()
        rows[1][1] = 'Renamed'
        rows.append([''] * 10 + ['notes'])
        with patch.object(WARMING.os, 'replace') as replace:
            self.assertFalse(WARMING.update_warming_csv(self.path, rows, self.rooms))
            replace.assert_not_called()
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_round_trip_maps_all_fields_and_preserves_unchanged_values(self):
        rows = sheet()
        rows[1][4] = 22.25
        self.assertTrue(WARMING.update_warming_csv(self.path, rows, self.rooms))
        self.assertEqual(self.path.read_bytes(), self.original.replace(b',21,10', b',22.25,10'))
        self.assertEqual(TARGETS.warming_parameters(read(self.path), self.rooms)['1'],
                         dict(a=100, b=-2.761, start_factor=1, end_factor=1.01,
                              t_min=14, t_max=22.25, t_off=10))

    def test_reject_entire_bad_table_without_touching_csv(self):
        for column, value in [(0, 2), (0, 3), (2, ''), (2, 15), (3, 22), (4, float('nan')),
                              (5, 0), (6, float('inf')), (7, False), (8, -1), (6, '#REF!')]:
            with self.subTest(column=column, value=value):
                rows = sheet()
                rows[1][column] = value
                with self.assertRaises(ValueError):
                    WARMING.update_warming_csv(self.path, rows, self.rooms)
                self.assertEqual(self.path.read_bytes(), self.original)
        for rows in ([], sheet()[:2], [['room_id']] + sheet()[1:], sheet() + [[3]], sheet() + [sheet()[1]]):
            with self.assertRaises(ValueError):
                WARMING.update_warming_csv(self.path, rows, self.rooms)
            self.assertEqual(self.path.read_bytes(), self.original)

    def test_failed_rename_keeps_previous_file_and_cleans_up(self):
        rows = sheet()
        rows[1][2] = 9
        with patch.object(WARMING.os, 'replace', side_effect=OSError('busy')):
            with self.assertRaises(OSError):
                WARMING.update_warming_csv(self.path, rows, self.rooms)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_missing_or_damaged_csv_can_be_restored(self):
        self.path.unlink()
        self.assertTrue(WARMING.update_warming_csv(self.path, sheet(), self.rooms))
        self.path.write_bytes(b'bad\n')
        self.assertTrue(WARMING.update_warming_csv(self.path, sheet(), self.rooms))
        self.assertEqual(TARGETS.warming_parameters(read(self.path), self.rooms)['2']['a'], 300)

    def sync_env(self):
        env = scheduler_environment()
        env.update(os=os, time=Mock(monotonic=Mock(return_value=100)), warming_sync={},
                   warming_csv_path=self.path.name, get_project_root=lambda: str(self.path.parent),
                   download_google_sheet_to_2D_array=Mock(return_value=sheet()),
                   heating_config={'heating_control_config_id': 'workbook'},
                   update_node=Mock(last_known_state_of_node={}), rooms_info=self.rooms,
                   update_warming_csv=WARMING.update_warming_csv)
        source = ROOT / 'services/schedule_and_config_updater.py'
        nodes = [node for node in ast.parse(source.read_text(encoding='utf-8')).body
                 if isinstance(node, ast.FunctionDef) and node.name == 'refresh_warming_params']
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), env)
        return env

    def test_startup_one_download_per_revision_even_if_edited_during_download(self):
        env = self.sync_env()
        refresh = env['refresh_warming_params']
        download = env['download_google_sheet_to_2D_array']
        updates = env['update_node'].last_known_state_of_node
        refresh()
        updates['room_registry'] = {'revision': 'unrelated'}
        refresh()
        download.assert_called_once_with('workbook', 'warming_params', unformatted=True)
        updates['warming_params'] = {'revision': 'one'}
        def edit(*args, **kwargs):
            updates['warming_params']['revision'] = 'two'
            return sheet()
        download.side_effect = edit
        refresh()
        refresh()
        refresh()
        self.assertEqual(download.call_count, 3)
        env['ServiceException'].assert_not_called()

    def test_offline_retry_invalid_table_and_immediate_correction(self):
        env = self.sync_env()
        refresh = env['refresh_warming_params']
        download = env['download_google_sheet_to_2D_array']
        download.side_effect = RuntimeError('offline')
        refresh()
        refresh()
        self.assertEqual(download.call_count, 1)
        download.side_effect = None
        download.return_value = sheet()[:2]
        env['time'].monotonic.return_value += 301
        refresh()
        self.assertEqual(env['ServiceException'].call_count, 2)
        self.assertEqual(self.path.read_bytes(), self.original)
        env['update_node'].last_known_state_of_node['warming_params'] = {'revision': 'corrected'}
        download.return_value = sheet()
        download.return_value[1][4] = 23
        refresh()
        self.assertEqual(TARGETS.warming_parameters(read(self.path), self.rooms)['1']['t_max'], 23)


class WarmingScheduleTests(unittest.TestCase):
    def test_all_seven_fields_invalidate_the_cached_schedule_once(self):
        env = scheduler_environment(baseline=1)
        env['generate_schedule'] = Mock(wraps=env['generate_schedule'])
        result = env['generate_condensed_schedule'](for_how_many_days=2)
        for field in ('t_max', 't_min', 'a', 'b', 'start_factor', 'end_factor', 't_off'):
            env['warming_params']['1'][field] += 1
            env['generate_schedule'].reset_mock()
            for _ in range(2):
                result = env['generate_condensed_schedule'](result['presence_with_override'],
                    result['schedule'], 2, result['requested_temps'], result['cycle_off_modes'])
            self.assertEqual(env['generate_schedule'].call_count, 1, field)
            self.assertEqual(result['schedule']['1'][DAY]['12'], 20.5)
        env['ServiceException'].assert_not_called()

    def test_nonpositive_time_constant_uses_intercept_for_both_curves(self):
        def generate(a, b, outdoor, target):
            env = scheduler_environment(requests=[request(target)])
            env['warming_params']['1'].update(a=a, b=b)
            env['get_scheduling_external_temperature'] = lambda *a: (outdoor, 'test')
            result = env['generate_condensed_schedule'](for_how_many_days=2)
            env['ServiceException'].assert_not_called()
            return result['schedule']
        for a, b, outdoor in [(78.64, 5.243, -15), (100, -5, 20), (149.028, -6.888, 22)]:
            for target in (21, 24):
                self.assertEqual(generate(a, b, outdoor, target), generate(a, 0, outdoor, target))
        self.assertNotEqual(generate(100, 5, 10, 24), generate(100, 0, 10, 24))

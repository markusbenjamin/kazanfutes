"""Offline tests of the response sheet through to room targets and votes."""
import unittest
from unittest.mock import Mock

import test_heating_control_fallback as fallback
import test_heating_control_pid_candidate as control
from test_heating_targets import (DAY, INTERPOLATION, ROOM_OFF, request, scheduler_environment)


HEADER = ['Timestamp', 'Melyik helyiségben?', 'Melyik naptól?', 'Melyik napig?', 'room_id', 'cancelled']
TODAY = int(DAY)
TOMORROW = str(TODAY + 1)


def row(start='2026-11-17', end='', cancel=False):
    return ['ignored', '[1] Old name', start, end, '1', str(cancel).upper()]


class ClosureInputTests(unittest.TestCase):
    def test_inclusive_overlap_single_day_cancel_and_rename(self):
        periods, bad = ROOM_OFF.read_closures(
            [HEADER, row('16/11/2026', '17/11/2026'), row('2026-11-17', '2026-11-18', True),
             row('2026-11-19')[:3], [], ['', '', '', '', '', False]], {'1': 'New name'})
        self.assertEqual(bad, [])
        self.assertEqual(periods, {'1': [[TODAY-1, TODAY], [TODAY+2, TODAY+2]]})
        days = ROOM_OFF.closure_days(periods, TODAY, 3, {}, {'1': {'t_off': 9}})
        self.assertEqual(days, {'1': {DAY: 9, str(TODAY + 2): 9}})

    def test_bad_rows_do_not_disable_good_ones(self):
        with self.assertRaises(ValueError):
            ROOM_OFF.read_closures([HEADER[:4]], {'1'})
        periods, bad = ROOM_OFF.read_closures([HEADER, row('error'), row(end='2026-11-16'),
            row()[:4] + ['2'], ['', '[2] Other', '2026-11-17'], row()], {'1'})
        self.assertEqual(bad, [2, 3, 4, 5])
        self.assertEqual(periods, {'1': [[TODAY, TODAY]]})

    def test_day_numbers_across_budapest_dst_changes(self):
        for start, end in [('2026-03-28', '2026-03-30'), ('2026-10-24', '2026-10-26')]:
            periods, _ = ROOM_OFF.read_closures([HEADER, row(start, end)], {'1'})
            first, last = periods['1'][0]
            self.assertEqual(last - first, 2)

    def test_edit_once_restart_offline_then_cancellation(self):
        env = scheduler_environment()
        env['heating_config']['room_master_off_id'] = 'sheet'
        revision = dict(revision='a')
        env.update(time=Mock(time=lambda: 100000), closure_cache_path='mocked', closure_sync={},
                   update_node=Mock(last_known_state_of_node={'room_master_off': revision}),
                   download_google_sheet_to_2D_array=Mock(return_value=[HEADER, row()]),
                   read_closures=ROOM_OFF.read_closures, load_json_to_dict=Mock(side_effect=RuntimeError),
                   export_json_list_to_json_file=Mock())
        refresh = env['refresh_room_closures']
        download = env['download_google_sheet_to_2D_array']
        refresh()
        refresh()
        env['load_json_to_dict'] = Mock(return_value=env['export_json_list_to_json_file'].call_args.args[0])
        env['closure_sync'].clear()
        refresh()
        download.assert_called_once_with('sheet')
        revision['revision'] = 'b'
        download.side_effect = RuntimeError('offline')
        refresh()
        refresh()
        self.assertEqual(download.call_count, 2)
        self.assertEqual(env['schedule_update_info']['closure_periods'], {'1': [[TODAY, TODAY]]})
        download.side_effect = None
        download.return_value = [HEADER, row(cancel=True)]
        revision['revision'] = 'c'
        refresh()
        refresh()
        self.assertEqual(download.call_count, 3)
        self.assertEqual(env['schedule_update_info']['closure_periods'], {})


class TimedRoomTests(unittest.TestCase):
    def generate(self, **kwargs):
        env = scheduler_environment(baseline=1, **kwargs)
        env['schedule_update_info']['closure_periods'] = {'1': [[TODAY, TODAY]]}
        result = env['generate_condensed_schedule'](for_how_many_days=2)
        env['ServiceException'].assert_not_called()
        return env, result

    def test_presence_blocked_until_midnight_no_early_ramp_then_auto(self):
        env, result = self.generate(presence=True)
        days = result['condensed_schedule']['1']
        self.assertEqual(set(days[DAY].values()), {10})
        self.assertEqual(set(days[TOMORROW].values()), {19.5})
        env['export_json_list_to_json_file'] = Mock()
        env['export_condensed_schedule_locally'](result['condensed_schedule'], {}, result['timed_off'])
        local = env['export_json_list_to_json_file'].call_args.args[0]
        self.assertNotIn('_timed_room_off', days)
        reader = fallback.AcquisitionTests().environment()
        reader.update(condensed_schedule=local, schedule_with_recent_history=INTERPOLATION.schedule_with_recent_history,
                      interpolate_set_temperature=INTERPOLATION.interpolate_set_temperature)
        for day, hour, target in [(TODAY, 23, 10), (TODAY+1, 0, 19.5)]:
            reader['generate_timepoint_info'] = lambda: dict(unix_day=day, hour_of_day=hour)
            state = reader['get_system_state']()
            self.assertEqual(state['set_temps_interp']['1'], target)
            self.assertEqual(state['timed_room_off'], {'1': 10} if day == TODAY else {})

    def test_cancellation_and_manual_on_restore_automatic_snapshot(self):
        for condition in ('cancel', 'on'):
            env, result = self.generate(presence=True)
            if condition == 'cancel':
                env['schedule_update_info']['closure_periods'] = {}
            else:
                env['heating_config']['room_1_on'] = '1'
            after = env['generate_condensed_schedule'](result['presence_with_override'], result['schedule'],
                2, result['requested_temps'], result['cycle_off_modes'])
            self.assertEqual(after['timed_off'], {})
            self.assertEqual(after['condensed_schedule']['1'][DAY]['12'], 21)

    def test_requests_keep_warmup_and_presence_offset_and_cycle_rules(self):
        for presence, mode, target in [(True, None, 23), (False, None, 21.5),
                                       (True, 1, 10), (True, 0, 23), (False, 0, 10)]:
            _, result = self.generate(presence=presence, requests=[request(23)],
                                      cycle_off=mode is not None, strong=mode)
            day = result['condensed_schedule']['1'][DAY]
            self.assertEqual(day['12'], target)
            self.assertEqual(day['14'], 10)
            if mode is None:
                self.assertGreater(day['11'], 10)

    def test_control_respects_manual_priority_booking_and_missing_sensors(self):
        rows = [['room_id', 'a', 'b', 'start', 'end', 'min', 'max', 't_off'],
                ['1', 100, 0, 1, 1.01, 14, 21, 10], ['2', 100, 0, 1, 1.01, 14, 24, 10]]
        for room, cycle, target, temp, source, vote in [
                (0, 0, 10, 8, 'timed_room_off', 1), (0, 0, 10, None, 'timed_room_off', 0),
                (0, 0, 22, None, 'room_request', 1), (1, 0, 10, None, 'room_master_on', 1),
                (0, -1, 22, None, 'cycle_master_off', 0), (0, 1, 10, None, 'cycle_master_on', 1)]:
            current = {}
            def setup(state):
                state['timed_room_off'] = {'1': 10}
                current['ref'] = state
            _, errors, _, saved = control.ControlIntegrationTests().run_control(
                temp=temp, switch_updates={'rooms': {'1': room}, 'cycles': {'1': cycle}},
                state_updates={'set_temps': {'1': target}, 'set_temps_interp': {'1': target}},
                state_transform=setup,
                env_updates={'load_csv_to_2D_array': lambda path: rows if path.endswith('warming_params.csv') else []})
            self.assertFalse(errors)
            self.assertEqual(current['ref']['target_sources']['1'], source)
            self.assertEqual(saved['system/control.json']['rooms']['1']['vote'], vote)

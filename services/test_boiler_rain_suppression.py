"""Offline regression for rain updates arriving during a longer watchdog scan."""
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from utils.boiler_power import collect_boiler_plugs
from utils.device_watchdog import candidates_for
from utils.rain_plug_control import off_expected


SCAN_START = datetime(2026, 12, 21, 14, 30, 1, tzinfo=timezone(timedelta(hours=1)))
MACS = {'boiler_1_plug': '00:11:22:33:44:55', 'boiler_2_plug': '00:11:22:33:44:66'}


def rain_state(checked_at):
    return {'version': 1, 'last_check': checked_at.timestamp(), 'rain_latched': True,
            'recovery_required': False, 'plugs': {name: {'mac': mac} for name, mac in MACS.items()}}


class BoilerRainSuppressionTests(unittest.TestCase):
    def collect(self, state, *, sample_time=None):
        config = {'boiler_power_devices': list(MACS),
                  'devices': {name: {'mac': mac} for name, mac in MACS.items()}}
        resolver = Mock()
        resolver.resolve_many.return_value = (
            {name: {'ip': '192.0.2.' + str(index)} for index, name in enumerate(MACS, 1)}, {})
        response = Mock()
        response.json.return_value = {'output': False, 'source': 'HTTP_in', 'apower': 0,
                                     'errors': [], 'temperature': {'tC': 40}}
        snapshot = Mock()
        snapshot.read_text.return_value = json.dumps(state)
        with patch('utils.boiler_power.load_shelly_config', return_value=config), \
             patch('utils.boiler_power.build_shelly_resolver', return_value=resolver), \
             patch('utils.boiler_power.requests.get', return_value=response), \
             patch('utils.rain_plug_control.Path', return_value=snapshot), \
             patch('utils.rain_plug_control.datetime') as clock:
            clock.now.return_value = sample_time or SCAN_START + timedelta(seconds=20)
            devices = collect_boiler_plugs('/unused', now=SCAN_START)
        for device in devices:
            device['facts']['armed'] = True
        return devices

    def test_rain_update_after_scan_start_suppresses_off_for_both_plugs(self):
        state = rain_state(SCAN_START + timedelta(seconds=3))
        devices = self.collect(state)
        for device in devices:
            with self.subTest(plug=device['name']):
                self.assertTrue(device['facts']['rain_off_expected'])
                self.assertEqual(candidates_for(device, {}, SCAN_START + timedelta(seconds=20)), [])

    def test_default_clock_is_sampled_after_reading_the_rain_state(self):
        state = rain_state(SCAN_START)
        clock = Mock()
        clock.now.return_value = SCAN_START
        snapshot = Mock()
        def read(**kwargs):
            # The manager publishes newer intent before this read completes.
            state['last_check'] = (SCAN_START + timedelta(seconds=3)).timestamp()
            clock.now.return_value = SCAN_START + timedelta(seconds=4)
            return json.dumps(state)
        snapshot.read_text.side_effect = read
        with patch('utils.rain_plug_control.Path', return_value=snapshot), \
             patch('utils.rain_plug_control.datetime', clock):
            self.assertTrue(off_expected('boiler_1_plug', MACS['boiler_1_plug']))

    def test_stale_future_or_unrelated_rain_state_still_raises_off_alert(self):
        sample = SCAN_START + timedelta(seconds=20)
        stale = rain_state(sample - timedelta(seconds=181))
        future = rain_state(sample + timedelta(seconds=1))
        wrong_device = rain_state(sample)
        wrong_device['plugs'] = {name: {'mac': 'different'} for name in MACS}
        normal = rain_state(sample)
        normal['rain_latched'] = False
        for state in (stale, future, wrong_device, normal):
            for device in self.collect(state, sample_time=sample):
                self.assertFalse(device['facts']['rain_off_expected'])
                self.assertEqual(candidates_for(device, {}, sample)[0]['kind'], 'output_off')

    def test_protection_and_connectivity_faults_are_not_hidden_by_rain(self):
        devices = self.collect(rain_state(SCAN_START))
        for device in devices:
            with self.subTest(plug=device['name']):
                faulty = copy.deepcopy(device)
                faulty['facts']['switch_errors'] = ['overtemp']
                self.assertEqual(candidates_for(faulty, {}, SCAN_START)[0]['kind'], 'switch_fault')
                faulty['facts']['reachable'] = False
                self.assertEqual(candidates_for(faulty, {}, SCAN_START)[0]['kind'], 'state_unknown')

    def test_missing_or_malformed_rain_state_does_not_suppress_alerts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            self.assertFalse(off_expected('boiler_1_plug', MACS['boiler_1_plug'], path=path))
            path.write_text('invalid json', encoding='utf-8')
            self.assertFalse(off_expected('boiler_1_plug', MACS['boiler_1_plug'], path=path))


if __name__ == '__main__':
    unittest.main()

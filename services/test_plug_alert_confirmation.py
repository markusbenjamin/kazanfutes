"""Transient connectivity is quiet; failed safety actions remain immediate."""
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import Mock

from services.shelly_plug_manager import control_plugs, deliver_alerts
from utils.rain_plug_control import advance, initial_state
from utils.device_watchdog import initial_incident_state, update_incidents


NOW = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
CONFIG = {'plugs': {'one': {}}}
SHELLY = {'devices': {'one': {'mac': '00:11:22:33:44:55'}}}


class RainAlertTests(unittest.TestCase):
    def setUp(self):
        self.state = advance(initial_state(), {
            'source': 'WS90', 'amount_mm': 0, 'source_errors': {},
        }, NOW.timestamp())
        self.client = Mock()
        self.client.resolve.return_value = 'one'
        self.client.status.return_value = {'output': True, 'errors': []}
        self.client.set_output.side_effect = lambda ip, on: {'output': on, 'errors': []}
        self.sender = Mock(return_value=True)

    def check(self, second, *, failed=False):
        self.client.resolve.side_effect = RuntimeError('timeout') if failed else None
        control_plugs(self.state, CONFIG, SHELLY, self.client, NOW.timestamp() + second)
        deliver_alerts(self.state, NOW.timestamp() + second, Mock(), self.sender)

    def test_isolated_failures_never_mail_or_queue_a_delayed_alert(self):
        for second in range(0, 600, 60):
            self.check(second, failed=second % 120 == 0)
        self.sender.assert_not_called()
        self.assertEqual(self.state['pending_notifications'], [])

    def test_third_failure_mails_once_and_three_successes_clear(self):
        self.check(0, failed=True); self.check(60, failed=True)
        self.sender.assert_not_called()
        self.state = json.loads(json.dumps(self.state))
        self.check(120, failed=True); self.check(180, failed=True)
        self.assertEqual(self.sender.call_count, 1)
        self.check(240); self.check(300)
        self.assertIn('plug:one', self.state['issues'])
        self.check(360)
        self.assertNotIn('plug:one', self.state['issues'])

    def test_short_recovery_does_not_rearm_another_email(self):
        for second in (0, 60, 120): self.check(second, failed=True)
        self.check(180); self.check(240)
        for second in (300, 360, 420): self.check(second, failed=True)
        self.assertEqual(self.sender.call_count, 1)

    def test_failed_rain_shutdown_escalates_an_already_mailed_outage(self):
        for second in (0, 60, 120): self.check(second, failed=True)
        self.state['desired_on'] = False
        self.check(180, failed=True); self.check(240, failed=True)
        self.assertEqual(self.sender.call_count, 2)

    def test_failed_switch_commands_alert_immediately(self):
        for desired in (True, False):
            with self.subTest(desired=desired):
                self.setUp()
                self.state['desired_on'] = desired
                self.client.status.return_value = {'output': not desired, 'errors': []}
                self.client.set_output.side_effect = RuntimeError('switch failed')
                self.check(0)
                self.client.set_output.assert_called_once_with('one', desired)
                self.sender.assert_called_once()

    def test_protection_fault_alerts_immediately_without_rearming_relay(self):
        self.client.status.return_value = {'output': False, 'errors': ['overtemp']}
        self.check(0)
        self.client.set_output.assert_not_called()
        self.sender.assert_called_once()

    def test_failed_delivery_survives_confirmed_recovery(self):
        self.sender.return_value = False
        for second in (0, 60, 120): self.check(second, failed=True)
        for second in (180, 240, 300): self.check(second)
        self.assertEqual(len(self.state['pending_notifications']), 1)
        self.sender.return_value = True
        self.check(420)
        self.assertIn('since cleared', self.sender.call_args.args[1])
        self.assertEqual(self.state['pending_notifications'], [])


class WatchdogConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.config = {'profiles': {'boiler_power_plug': {'class': 'critical', 'open_after_runs': 1}},
                       'connectivity': {'enabled': True}}
        self.state = initial_incident_state()

    def check(self, second, *, failed=False, output=True, errors=()):
        facts = {'armed': True, 'reachable': not failed,
                 'output_on': None if failed else output,
                 'collection_error': 'timeout' if failed else None,
                 'switch_errors': list(errors)}
        device = {'device_id': 'plug:two', 'name': 'two', 'category': 'boiler_power_plug',
                  'profile': 'boiler_power_plug', 'facts': facts}
        self.state, opened, solved = update_incidents(
            self.state, [device], self.config, NOW + timedelta(seconds=second),
            scope_device_ids={'plug:two'})
        return opened, solved

    def test_parallel_collectors_cannot_confirm_a_brief_outage(self):
        for second in (0, 10, 20, 60):
            self.assertEqual(self.check(second, failed=True)[0], [])
        opened, _ = self.check(120, failed=True)
        self.assertEqual(opened[0]['kind'], 'state_unknown')

    def test_good_observation_resets_unconfirmed_failure(self):
        self.check(0, failed=True); self.check(60, failed=True); self.check(90)
        self.assertEqual(self.check(120, failed=True)[0], [])
        self.assertEqual(self.state['active'], {})

    def test_recovery_requires_three_healthy_observations_over_two_minutes(self):
        for second in (0, 60, 120): self.check(second, failed=True)
        for second in (180, 190, 200, 240):
            self.assertEqual(self.check(second)[1], [])
        _, solved = self.check(300)
        self.assertEqual(solved[0]['kind'], 'state_unknown')

    def test_failure_during_recovery_restarts_confirmation(self):
        for second in (0, 60, 120): self.check(second, failed=True)
        self.check(180); self.check(240); self.check(250, failed=True)
        self.assertEqual(self.check(300)[1], [])
        self.assertEqual(self.check(360)[1], [])
        self.assertEqual(len(self.check(420)[1]), 1)

    def test_relay_off_and_protection_fault_remain_immediate(self):
        for args, kind in (({'output': False}, 'output_off'),
                           ({'errors': ['overtemp']}, 'switch_fault')):
            with self.subTest(kind=kind):
                self.setUp()
                opened, _ = self.check(0, **args)
                self.assertEqual(opened[0]['kind'], kind)


if __name__ == '__main__':
    unittest.main()

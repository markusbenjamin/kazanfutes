"""Learn occupancy patterns without letting one damaged record stall updates."""

from datetime import datetime, timedelta
from pathlib import Path

from utils.occupancy import known_presence_fraction
from utils.occupancy_training import load_training_day, publish_occupancy_patterns
from utils.project import (
    ModuleException, ServiceException, generate_timepoint_info, get_project_root,
    get_rooms_info, get_rooms_occupancy, log, mean_without_none, report,
    transpose_dict,
)


def main():
    success = False
    diagnostics = {"training_records": 0, "skipped_training_records": {},
                   "missing_training_days": [], "empty_training_days": []}
    try:
        root = Path(get_project_root())
        now = datetime.now()
        rooms_info = get_rooms_info(False)
        occupancy_patterns = {}

        minute_resolution = 5
        occupancy_threshold = 15
        for offset in range(28, 0, -1):
            day = now - timedelta(days=offset)
            daystamp = day.strftime('%Y-%m-%d')
            path = root / 'data/logs/presence' / f'presence_all.json.{daystamp}'
            try:
                log_for_day, skipped = load_training_day(path)
            except FileNotFoundError:
                diagnostics['missing_training_days'].append(daystamp)
                continue
            diagnostics['training_records'] += len(log_for_day)
            if skipped:
                diagnostics['skipped_training_records'][daystamp] = skipped
                report(f'Skipped {len(skipped)} damaged presence records for '
                       f'{daystamp} (lines {skipped[:5]}).', verbose=True)
            if not log_for_day:
                diagnostics['empty_training_days'].append(daystamp)
                continue

            start_of_day = day.replace(hour=0, minute=0, second=0, microsecond=0)
            day_of_week = generate_timepoint_info(day)['day_of_week']
            hourly_ts = [
                [(start_of_day + timedelta(hours=h, minutes=m)).strftime('%Y-%m-%d-%H-%M-%S')
                 for m in range(0, 60, minute_resolution)]
                for h in range(0, 24)
            ]

            for h in range(0, 24):
                occ_for_hour = transpose_dict(get_rooms_occupancy(
                    log=log_for_day, threshold=occupancy_threshold, timestamps=hourly_ts[h]))
                for room in rooms_info:
                    hours = occupancy_patterns.setdefault(room, {}).setdefault(day_of_week, {})
                    hours.setdefault(h, []).append(
                        known_presence_fraction(occ_for_hour[room].values()))

        known_hours = 0
        for days in occupancy_patterns.values():
            for hours in days.values():
                for hour, samples in hours.items():
                    hours[hour] = mean_without_none(samples, None)
                    known_hours += hours[hour] is not None
        if not known_hours:
            raise ValueError('No known occupancy observations in the training window; '
                             'retaining the previous profile')

        publish_occupancy_patterns(
            root / 'config/scheduling/local_scheduling_files/occupancy.json',
            occupancy_patterns,
        )
        report('Successfully extracted presence patterns.', verbose=True)
        success = True
    except ModuleException as e:
        ServiceException('Module error while extracting presence patterns.',
                         original_exception=e, severity=2)
    except Exception:
        ServiceException('Unexpected error while extracting presence patterns.', severity=2)
    finally:
        log({'success': success, **diagnostics})
    return 0 if success else 1


if __name__ == '__main__':
    raise SystemExit(main())

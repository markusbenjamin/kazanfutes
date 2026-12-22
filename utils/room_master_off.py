"""Calendar-day room closures from the room-off form. No device I/O."""
import re
from datetime import date, datetime


def _day(value):
    # Match the scheduler's local calendar day even at DST changes.
    for fmt in ('%Y-%m-%d', '%d/%m/%Y'):
        try:
            return (datetime.strptime(value, fmt).date() - date(1970, 1, 1)).days
        except ValueError:
            pass
    raise ValueError('Invalid closure date')


def read_closures(rows, rooms):
    """Keep distinct intervals so cancelling one never cancels an overlap."""
    header = ['Melyik helyiségben?', 'Melyik naptól?', 'Melyik napig?', 'room_id', 'cancelled']
    if not rows or rows[0][1:6] != header:
        raise ValueError('Unexpected room closure sheet columns')
    periods = {}
    invalid = []
    for number, row in enumerate(rows[1:], 2):
        fields = [str(x).strip() for x in row[1:6]]
        label, start, end, room, cancelled = fields + [''] * (5 - len(fields))
        if cancelled.upper() == 'TRUE' or not any((label, start, end, room)):
            continue
        # A bad public submission must not block other bookings or cancellations.
        match = re.match(r'^\[([1-9]\d*)\]\s+', label)
        if (not match or match[1] not in rooms or (room and room != match[1])
                or cancelled.upper() not in ('', 'FALSE')):
            invalid.append(number)
            continue
        try:
            first, last = _day(start), _day(end or start)
        except ValueError:
            invalid.append(number)
            continue
        if last < first:
            invalid.append(number)
            continue
        periods.setdefault(match[1], []).append([first, last])
    return periods, invalid


def closure_days(periods, today, count, config, params):
    """Expand only the active schedule horizon. Manual room switches win."""
    days = {}
    for room, intervals in periods.items():
        if room not in params or int(config.get(f'room_{room}_on', 0)) != 0:
            continue
        for day in range(today, today + count):
            if any(start <= day <= end for start, end in intervals):
                days.setdefault(room, {})[str(day)] = params[room]['t_off']
    return days

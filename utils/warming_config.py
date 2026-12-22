"""Import the heating workbook's room parameters into the shared local CSV."""
import csv
import math
import os
from pathlib import Path
import tempfile

from utils.heating_targets import warming_parameters


SHEET_HEADER = ['room_id', 'display_name', 't_off', 't_min', 't_max', 'a', 'b',
                'start_factor', 'end_factor']
CSV_HEADER = ['room_id', 'a', 'b', 'start factor', 'end factor', 'tMin', 'tMax', 't_off']


def warming_sheet_rows(rows, rooms):
    """Only A:I are inputs. Ignore display names, which follow the room registry."""
    if not rows or rows[0][:9] != SHEET_HEADER:
        raise ValueError('Unexpected warming_params header in A1:I1')
    table = [CSV_HEADER]
    for line, row in enumerate(rows[1:], 2):
        if not any(str(value).strip() for value in row[:9]):
            continue
        if len(row) < 9 or any(type(value) not in (int, float) or not math.isfinite(value)
                              for value in row[2:9]):
            raise ValueError(f'Expected seven numeric values in warming_params row {line}')
        off, low, high, a, b, start, end = row[2:9]
        if not 0 < off <= low <= high:
            raise ValueError(f'Expected 0 < t_off <= t_min <= t_max in warming_params row {line}')
        if min(a, start, end) <= 0 or not math.isfinite(low * start + high * end):
            raise ValueError(f'Invalid warming curve in warming_params row {line}')
        table.append([str(row[0]).strip(), a, b, start, end, low, high, off])
    # Reuse the controller's checks for missing, unknown or duplicate IDs.
    warming_parameters(table, rooms)
    return table


def update_warming_csv(path, rows, rooms):
    """Validate first, then replace in one rename so readers see a whole file."""
    path = Path(path)
    table = warming_sheet_rows(rows, rooms)
    try:
        with path.open(encoding='utf-8', newline='') as source:
            old = list(csv.reader(source))
        current = warming_parameters(old, rooms)
    except (FileNotFoundError, UnicodeError, csv.Error, IndexError, ValueError):
        current = None
    if current is not None:
        if current == warming_parameters(table, rooms):
            return False
        # Retain row order and spelling of unchanged numbers for useful Git diffs.
        by_room = {row[0]: row for row in table[1:]}
        table = [CSV_HEADER]
        for previous in old[1:]:
            row = by_room[previous[0].strip()]
            for col in range(1, len(previous)):
                if previous[col].strip() and float(previous[col]) == row[col]:
                    row[col] = previous[col]
            table.append(row)

    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='',
                dir=path.parent, prefix='.' + path.name + '.', suffix='.lock', delete=False) as out:
            temporary = Path(out.name)
            csv.writer(out, lineterminator='\n').writerows(table)
            out.flush()
            os.fsync(out.fileno())
        if path.exists():
            temporary.chmod(path.stat().st_mode & 0o777)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True

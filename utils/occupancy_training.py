"""Read imperfect presence archives and publish complete occupancy profiles."""

import json
import os
from pathlib import Path
import stat
import tempfile


def load_training_day(path):
    """Keep valid observations on either side of damaged NDJSON records.

    Return skipped line numbers for execution-log diagnostics. Missing or
    unreadable files remain distinguishable from individual damaged records.
    """
    records, skipped = [], []
    with open(path, encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                skipped.append(number)
                continue
            if (not isinstance(record, dict)
                    or not isinstance(record.get("timestamp"), str)
                    or not isinstance(record.get("states"), dict)):
                skipped.append(number)
                continue
            records.append(record)
    return records, skipped


def publish_occupancy_patterns(path, patterns):
    """Leave the previous profile intact until its replacement is complete."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    descriptor, temporary = tempfile.mkstemp(
        prefix=".occupancy-", suffix=".tmp", dir=path.parent,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(patterns, output, indent=4, allow_nan=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)

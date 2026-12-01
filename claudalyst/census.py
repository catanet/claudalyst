"""Record-class census of one transcript: counts only, never record text.

`record_classes` is the class count the parser makes while it parses the
byte range, with zero counts removed. `python3 -m claudalyst.census
<transcript>` prints the counts as JSON.
"""

import json
import sys
from pathlib import Path
from typing import Dict, List, Optional

from claudalyst.transcript import parse


def record_classes(path: Path, end: Optional[int] = None) -> Dict[str, int]:
    """Counts of each record class in the complete lines of bytes [0, end); zero counts are omitted.

    `queued_only` counts a queued prompt that appears once, through either its
    attachment or its record. `suggestions` counts accepted prompt suggestions,
    apart from `typed`. `pastes` counts human prompts that carry a pasted block.
    `malformed_records` and `oversized_records` count records the parser skipped.
    """
    return {k: v for k, v in sorted(parse(path, end=end).classes.items()) if v}


def main(argv: List[str]) -> int:
    if len(argv) != 1:
        print("usage: python3 -m claudalyst.census <transcript>", file=sys.stderr)
        return 2
    path = Path(argv[0])
    if not path.is_file():
        print("not a file", file=sys.stderr)
        return 1
    print(json.dumps(record_classes(path), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

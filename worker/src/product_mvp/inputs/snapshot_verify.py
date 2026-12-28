from __future__ import annotations

import argparse
import json
import re

from product_mvp.config import get_settings
from product_mvp.inputs.snapshot import SnapshotPersistenceError
from product_mvp.inputs.store import verify_latest_snapshot


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description="Verify immutable snapshot invariants without printing Part # values."
    )
    command.add_argument("project_id")
    return command


def main() -> None:
    args = parser().parse_args()
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.project_id) is None:
        raise SystemExit("Invalid project_id")
    try:
        settings = get_settings()
        result = verify_latest_snapshot(
            settings.database_url.get_secret_value(),
            args.project_id,
        )
    except SnapshotPersistenceError as exc:
        raise SystemExit(str(exc)) from None
    if result is None:
        raise SystemExit("Snapshot not found")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["verified"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()

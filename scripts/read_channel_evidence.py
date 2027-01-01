"""只读回读渠道审批事件与证据链记录。

用法::

    .venv/Scripts/python.exe scripts/read_channel_evidence.py --run-id <run_id>
    .venv/Scripts/python.exe scripts/read_channel_evidence.py --hitl-id <hitl_id>

输出 JSON：渠道审批事件、关联审计记录、run 快照摘要与审计链校验。
不写任何状态、不调用外部服务。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.audit.channel_audit import readback_channel_evidence
from app.config import settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", default="")
    parser.add_argument("--hitl-id", default="")
    parser.add_argument("--trace-id", default="")
    parser.add_argument("--logs-dir", default="")
    parser.add_argument("--run-dir", default="")
    args = parser.parse_args(argv)
    if not any((args.run_id, args.hitl_id, args.trace_id)):
        parser.error("at least one of --run-id / --hitl-id / --trace-id is required")
    data = readback_channel_evidence(
        args.logs_dir or settings.log_dir,
        run_id=args.run_id,
        hitl_id=args.hitl_id,
        trace_id=args.trace_id,
        run_dir=args.run_dir or settings.delivery_run_record_dir,
    )
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

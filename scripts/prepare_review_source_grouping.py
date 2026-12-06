"""从已保存的决算分析生成共同发现。默认只输出提案。"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.services.review_source_grouping import prepare_current_grouping


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_ids", nargs="+")
    parser.add_argument("--publish", action="store_true", help="为指定当前未结案材料启用归类")
    args = parser.parse_args()

    async def run():
        for job_id in dict.fromkeys(args.job_ids):
            result = await prepare_current_grouping(job_id, publish=args.publish)
            print(json.dumps({"job_id": job_id, **result}, ensure_ascii=False))

    asyncio.run(run())


if __name__ == "__main__":
    main()

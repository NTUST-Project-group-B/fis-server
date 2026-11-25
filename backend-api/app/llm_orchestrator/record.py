"""紀錄檔:每次問答寫一行 JSON(JSONL)。

暫代 `advice_log`(SQLite 暫緩)。接上 SQLite 後改寫入資料表。
欄位是草案，見 `AgentResult`。
"""

import json
from pathlib import Path
from typing import Any


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

#!/bin/sh
set -e

# 初始化数据库（建表）
python -c "from app.db import init_db; init_db()"

# 可选：空库时载入演示数据，便于网页直接演示导入/更正/复核
if [ "${SEED_DEMO:-0}" = "1" ]; then
  python - <<'PY'
import os
import sqlite3

from app.db import _db_path

need_seed = True
if _db_path().exists():
    conn = sqlite3.connect(_db_path())
    try:
        n = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        need_seed = n == 0
    finally:
        conn.close()

if need_seed:
    from app.importer import import_csv
    from app.rules_service import update_rule

    with open("demo/rules.csv", "rb") as f:
        rules_text = f.read().decode("utf-8")
    for line in rules_text.splitlines()[1:]:
        if not line.strip():
            continue
        family, mc, mf = [x.strip() for x in line.split(",")]
        update_rule(family, int(mc), int(mf))

    # 仅播种规则与首批季报；更正、补报、退回样本留给网页演示操作
    with open(os.path.join("demo", "quarterly_season1_3.csv"), "rb") as f:
        result = import_csv("quarterly_season1_3.csv", f.read())
    print(f"[seed] quarterly_season1_3.csv: accepted={result.accepted} "
          f"inserted={result.inserted} replayed={result.replayed} "
          f"errors={result.errors}")
    print("[seed] demo data loaded")
else:
    print("[seed] database not empty, skip seeding")
PY
fi

exec "$@"

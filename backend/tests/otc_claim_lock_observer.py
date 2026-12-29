"""只读采样隔离验收库的真实流水行锁等待。输出不包含 SQL 文本或凭据。"""

import json
import os
from time import sleep

import psycopg
from sqlalchemy.engine import make_url

WAITERS = r"""
    SELECT substring(query FROM '/\* otc_receipt_lock:([0-9]+)'),
           pid, pg_blocking_pids(pid),
           floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint
    FROM pg_stat_activity
    WHERE datname = current_database() AND pid <> pg_backend_pid()
      AND state = 'active' AND wait_event_type = 'Lock'
      AND query LIKE 'SELECT /* otc_receipt_lock:%'
"""


def main() -> None:
    url = make_url(os.environ["MAKB_OTC_OBSERVE_DATABASE_URL"]).set(drivername="postgresql")
    with psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as db:
        print(json.dumps({"type": "ready"}), flush=True)
        observed: set[tuple[int, int]] = set()
        while True:
            # 进程仅在实际 Chrome 样本验收期间启用，由跑测进程负责停止。
            for receipt, waiter, blockers, at in db.execute(WAITERS):
                key = (int(receipt), waiter)
                if blockers and key not in observed:
                    observed.add(key)
                    print(json.dumps({
                        "type": "wait", "receipt": key[0], "waiter": waiter,
                        "blockers": blockers, "observedAt": at,
                    }), flush=True)
            sleep(0.005)


if __name__ == "__main__":
    try:
        main()
    except (KeyError, psycopg.Error, ValueError) as error:
        print(json.dumps({"type": "error", "error": type(error).__name__}), flush=True)
        raise SystemExit(1) from None

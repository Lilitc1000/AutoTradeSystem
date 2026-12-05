"""换月对齐只读审计脚本测试（new/old/both/unknown/no_bar + 报告产出）。

全部使用 tmp_path 临时 Parquet/JSON，不访问生产数据、不写 bars。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pandas as pd

from scripts.data import audit_roll_alignment as script


def _event(ts: str, old: str = "3000", new: str = "3100") -> dict[str, object]:
    return {
        "ts": ts,
        "old_contract": "rb2601",
        "new_contract": "rb2605",
        "old_price": old,
        "new_price": new,
        "source": "tq_daily",
        "verified": True,
        "validation": "ok_tq_daily",
    }


def _write_bars(bars_dir: Path) -> Path:
    bars_dir.mkdir(parents=True, exist_ok=True)
    path = bars_dir / "rb.parquet"
    pd.DataFrame(
        {
            "symbol": ["rb", "rb", "rb", "rb"],
            "interval_minutes": [1, 1, 1, 1],
            "ts": pd.to_datetime(
                [
                    "2026-01-05 09:00:00",
                    "2026-01-05 10:00:00",
                    "2026-01-05 11:00:00",
                    "2026-01-05 13:00:00",
                ]
            ),
            "open": [3100.0, 3000.0, 3000.0, 3050.0],
            "high": [3102.0, 3002.0, 3102.0, 3060.0],
            "low": [3099.0, 2999.0, 2999.0, 3049.0],
            "close": [3101.0, 3001.0, 3100.0, 3060.0],
            "volume": [10.0, 11.0, 12.0, 13.0],
            "open_interest": [100.0, 101.0, 102.0, 103.0],
            "contract": ["rb2601", "rb2601", "rb2605", "rb2605"],
            "source": ["tq", "tq", "tq", "tq"],
        }
    ).to_parquet(path, index=False)
    return path


def _write_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    bars_dir = tmp_path / "bars" / "1m"
    bars_path = _write_bars(bars_dir)
    events: dict[str, list[dict[str, object]]] = {
        "rb": [
            _event("2026-01-06T09:00:00"),  # 后 1 小时内无 bar → no_bar
            _event("2026-01-05T13:00:00"),  # 3050/3060 → unknown
            _event("2026-01-05T11:00:00"),  # 3000/3100 → both
            _event("2026-01-05T10:00:00"),  # 3000/3001 → old
            _event("2026-01-05T12:30:00"),  # 无精确 bar，取 13:00 第一根 → unknown
            _event("2026-01-05T09:00:00"),  # 3100/3101 → new
        ],
        # 该品种没有 1m 文件：旧事件只记 no_bar，不报错
        "hc": [_event("2025-01-01T09:00:00", old="3500", new="3600")],
    }
    events_path = tmp_path / "roll_events_validated.json"
    events_path.write_text(json.dumps(events, ensure_ascii=False), encoding="utf-8")
    return events_path, bars_dir, bars_path


def test_audit_classifies_new_old_both_unknown_and_no_bar(tmp_path: Path) -> None:
    events_path, bars_dir, _ = _write_fixture(tmp_path)
    events = script.load_events(events_path)

    rows = script.audit_events(events, bars_dir)

    assert rows[0]["symbol"] == "hc"
    assert rows[0]["status"] == "no_bar"
    assert rows[0]["bar_ts"] is None
    rb_rows = [row for row in rows if row["symbol"] == "rb"]
    assert [row["status"] for row in rb_rows] == [
        "new",
        "old",
        "both",
        "unknown",
        "unknown",
        "no_bar",
    ]
    # 12:30 无精确 bar，回退到 13:00 第一根（1 小时窗口内）
    assert rb_rows[3]["ts"] == "2026-01-05 12:30:00"
    assert rb_rows[3]["bar_ts"] == "2026-01-05 13:00:00"
    assert rb_rows[5]["bar_ts"] is None


def test_main_writes_json_and_markdown(tmp_path: Path) -> None:
    events_path, bars_dir, _ = _write_fixture(tmp_path)
    output_dir = tmp_path / "out"

    code = script.main(
        [
            "--events",
            str(events_path),
            "--bars-dir",
            str(bars_dir),
            "--output-dir",
            str(output_dir),
        ]
    )

    assert code == 0
    json_path = output_dir / script.JSON_NAME
    markdown_path = output_dir / script.MARKDOWN_NAME
    assert json_path.exists()
    assert markdown_path.exists()
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["total"] == 7
    assert payload["status"] == {
        "new": 1,
        "old": 1,
        "both": 1,
        "unknown": 2,
        "no_bar": 2,
    }
    assert payload["by_symbol"]["rb"]["new"] == 1
    assert payload["by_symbol"]["hc"]["no_bar"] == 1
    new_row = next(row for row in payload["rows"] if row["status"] == "new")
    assert new_row["bar_ts"] == "2026-01-05 09:00:00"
    assert new_row["current_contract"] == "rb2601"
    assert new_row["action"] == "keep_new"
    markdown = markdown_path.read_text(encoding="utf-8")
    assert "# Roll alignment audit" in markdown
    assert "## 按品种" in markdown
    assert "| hc |" in markdown
    assert "needs_old" in markdown


def test_audit_does_not_modify_bars(tmp_path: Path) -> None:
    events_path, bars_dir, bars_path = _write_fixture(tmp_path)
    before = bars_path.read_bytes()

    rows = script.audit_events(script.load_events(events_path), bars_dir)
    script.write_report(script.build_report(rows), tmp_path / "out")

    assert bars_path.read_bytes() == before
    assert sorted(path.name for path in bars_dir.glob("*.parquet")) == ["rb.parquet"]


def test_symbols_and_date_filters(tmp_path: Path) -> None:
    events_path, bars_dir, _ = _write_fixture(tmp_path)

    rows = script.audit_events(
        script.load_events(events_path),
        bars_dir,
        start=datetime(2026, 1, 5),
        end=datetime(2026, 1, 5, 23, 59, 59),
        symbols={"rb"},
    )

    assert len(rows) == 5
    assert {row["symbol"] for row in rows} == {"rb"}
    assert all(str(row["ts"]).startswith("2026-01-05") for row in rows)

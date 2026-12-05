"""安装验收单批量申报 → 采集计划首轮发行（ durable feature ）。

业务规则（与验收场景一一对应）：

* 一张安装验收单（``sheet_no``）声明同一桥段（``segment``）的整组设备，
  施工员一次提交整单；
* 同一传感器编号只能存在一个 ``active`` 安装关系（``install_relations``
  上的部分唯一索引在数据库层兜底）；
* 批量申报按设备逐条核对：本单已登记的设备重交时幂等跳过（不复制），
  落在另一验收单/另一桥段的设备判为冲突，响应回传原安装单号；
* 同一验收单号的再次提交记为“补正重交”，原始提交与每次补正结果均
  不可变、可查询（``install_submissions`` / ``install_submission_items``）；
* 首轮发行逐条核对安装批验收结果与每台设备的采样频率：缺频率或仍有
  冲突的设备不得进入首轮计划；发行回执（``collection_issues``）关联
  原安装单；
* 已发行回执与已生成的采集计划永不被改写；核对结果变化后再次发行会
  生成新一轮修订回执（``round`` 递增、``based_on_issue_no`` 指向前轮），
  旧回执、旧计划原样保留。

存储沿用 ``app/dispatch_feature.py`` 的做法：独立 SQLite，路径由
``INSTALL_BATCH_DB`` 覆盖（测试可指向临时目录），每次调用按当前环境解析。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic import AliasChoices

from app.store import store

logger = logging.getLogger("app.install_feature")

router = APIRouter(tags=["安装验收批量申报"])


class BatchError(ValueError):
    """批量申报/发行的业务校验错误，路由层映射为 422。"""


class NotFoundError(LookupError):
    """单据/回执/关系不存在，路由层映射为 404。"""


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------

def db_path() -> Path:
    return Path(os.environ.get("INSTALL_BATCH_DB", "runtime/install_batch.sqlite3"))


@contextmanager
def db(write: bool = False):
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        _bootstrap(conn)
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.commit()
    except Exception:
        if write:
            conn.rollback()
        raise
    finally:
        conn.close()


def _bootstrap(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS install_sheets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sheet_no TEXT NOT NULL UNIQUE,
            segment TEXT NOT NULL,
            constructor TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '已申报',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS install_sheet_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sheet_no TEXT NOT NULL,
            sensor_no TEXT NOT NULL,
            measure_type TEXT NOT NULL DEFAULT '',
            frequency TEXT NOT NULL DEFAULT '',
            seq INTEGER NOT NULL DEFAULT 0,
            UNIQUE(sheet_no, sensor_no)
        );
        CREATE TABLE IF NOT EXISTS install_submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            submission_no TEXT NOT NULL UNIQUE,
            sheet_no TEXT NOT NULL,
            kind TEXT NOT NULL,
            kind_label TEXT NOT NULL,
            constructor TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL,
            summary TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS install_submission_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            submission_no TEXT NOT NULL,
            sheet_no TEXT NOT NULL,
            sensor_no TEXT NOT NULL,
            measure_type TEXT NOT NULL DEFAULT '',
            frequency TEXT NOT NULL DEFAULT '',
            frequency_ok INTEGER NOT NULL DEFAULT 0,
            outcome TEXT NOT NULL,
            outcome_label TEXT NOT NULL DEFAULT '',
            relation_id INTEGER,
            sensor_entry_id INTEGER,
            original_sheet_no TEXT NOT NULL DEFAULT '',
            original_segment TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS install_relations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_no TEXT NOT NULL,
            sheet_no TEXT NOT NULL,
            segment TEXT NOT NULL,
            measure_type TEXT NOT NULL DEFAULT '',
            frequency TEXT NOT NULL DEFAULT '',
            constructor TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            released_at TEXT NOT NULL DEFAULT '',
            release_reason TEXT NOT NULL DEFAULT ''
        );
        CREATE UNIQUE INDEX IF NOT EXISTS ux_install_relation_active_sensor
            ON install_relations(sensor_no) WHERE status = 'active';
        CREATE TABLE IF NOT EXISTS collection_issues (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_no TEXT NOT NULL UNIQUE,
            sheet_no TEXT NOT NULL,
            round INTEGER NOT NULL,
            round_label TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT '已发行',
            based_on_issue_no TEXT NOT NULL DEFAULT '',
            operator TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            revision_reason TEXT NOT NULL DEFAULT '',
            decision_signature TEXT NOT NULL,
            included_sensors TEXT NOT NULL DEFAULT '[]',
            excluded_sensors TEXT NOT NULL DEFAULT '[]',
            plan_entry_id INTEGER,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS collection_issue_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_no TEXT NOT NULL,
            sensor_no TEXT NOT NULL,
            included INTEGER NOT NULL,
            decision TEXT NOT NULL,
            decision_label TEXT NOT NULL DEFAULT '',
            frequency TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            original_sheet_no TEXT NOT NULL DEFAULT '',
            original_segment TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.commit()
    # 预置 B1/IA-B1-007/S4 冲突场景；测试如需完全干净的库可设
    # INSTALL_BATCH_SEED=0（或直接使用全新临时库并自行造数）。
    if os.environ.get("INSTALL_BATCH_SEED", "1") != "0":
        _seed_scenario(conn)
    conn.commit()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_no(prefix: str) -> str:
    return f"{prefix}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid4().hex[:6].upper()}"


# ---------------------------------------------------------------------------
# 预置场景：B1 验收单 IA-B1-007 已登记 S4（另一桥段），S5 尚可用；
# B2 的整单申报由调用方（施工员/验收脚本）发起。
# ---------------------------------------------------------------------------

SEED_ORIGINAL_SHEET = "IA-B1-007"
SEED_ORIGINAL_SEGMENT = "B1"
SEED_CONFLICT_SENSOR = "S4"
SEED_AVAILABLE_SENSOR = "S5"
SEED_NIGHT_PLAN_NO = "PERI-NIGHT-B2"


def _seed_scenario(conn: sqlite3.Connection) -> None:
    count = conn.execute("SELECT COUNT(*) AS c FROM install_sheets").fetchone()["c"]
    if count:
        return
    ts = "2026-12-01 09:30:00"
    conn.execute(
        "INSERT INTO install_sheets(sheet_no,segment,constructor,note,status,created_at,updated_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (SEED_ORIGINAL_SHEET, SEED_ORIGINAL_SEGMENT, "王监理",
         "B1 桥段安装验收单（预置：S4 已由本单登记）", "验收通过·已登记", ts, ts),
    )
    conn.execute(
        "INSERT INTO install_sheet_items(sheet_no,sensor_no,measure_type,frequency,seq)"
        " VALUES(?,?,?,?,?)",
        (SEED_ORIGINAL_SHEET, SEED_CONFLICT_SENSOR, "应变", "100Hz", 1),
    )
    cur = conn.execute(
        "INSERT INTO install_relations(sensor_no,sheet_no,segment,measure_type,frequency,"
        "constructor,status,created_at) VALUES(?,?,?,?,?,?, 'active', ?)",
        (SEED_CONFLICT_SENSOR, SEED_ORIGINAL_SHEET, SEED_ORIGINAL_SEGMENT,
         "应变", "100Hz", "王监理", ts),
    )
    relation_id = cur.lastrowid
    payload = {
        "sheet_no": SEED_ORIGINAL_SHEET,
        "segment": SEED_ORIGINAL_SEGMENT,
        "constructor": "王监理",
        "note": "B1 桥段 S4 安装验收",
        "devices": [
            {"sensor_no": SEED_CONFLICT_SENSOR, "measure_type": "应变", "frequency": "100Hz"}
        ],
    }
    summary = {"devices": 1, "registered": 1, "already_registered": 0,
                "conflict": 0, "frequency_missing": 0}
    submission_no = "SUB-SEED-IA-B1-007"
    conn.execute(
        "INSERT INTO install_submissions(submission_no,sheet_no,kind,kind_label,constructor,"
        "note,payload,summary,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (submission_no, SEED_ORIGINAL_SHEET, "original", "原始申报", "王监理",
         "B1 桥段 S4 安装验收", json.dumps(payload, ensure_ascii=False),
         json.dumps(summary, ensure_ascii=False), ts),
    )
    conn.execute(
        "INSERT INTO install_submission_items(submission_no,sheet_no,sensor_no,measure_type,"
        "frequency,frequency_ok,outcome,outcome_label,relation_id,original_sheet_no,"
        "original_segment,reason,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (submission_no, SEED_ORIGINAL_SHEET, SEED_CONFLICT_SENSOR, "应变", "100Hz", 1,
         "registered", "已登记", relation_id, "", "",
         f"传感器 {SEED_CONFLICT_SENSOR} 已按验收单 {SEED_ORIGINAL_SHEET} 在桥段 "
         f"{SEED_ORIGINAL_SEGMENT} 登记唯一活动安装关系。",
         "预置场景数据"),
    )


# ---------------------------------------------------------------------------
# 入参归一化（同时接受英文键与中文契约键，以及 {"values": {...}} 包装）
# ---------------------------------------------------------------------------

_TOP_KEYS = {
    "sheet_no": ("sheet_no", "验收单号", "安装单号", "单据编号", "申请单号",
                 "验收单编号", "安装验收单号", "单号"),
    "segment": ("segment", "安装桥段", "桥段", "段号", "所属桥段", "桥段编号"),
    "constructor": ("constructor", "施工员", "负责人", "申报人", "填报人", "经办人"),
    "note": ("note", "备注", "备注说明", "说明"),
    "devices": ("devices", "设备列表", "设备清单", "设备", "明细", "items", "lines"),
    "operator": ("operator", "经办人", "操作人"),
    "reason": ("reason", "补正原因", "修订原因", "原因", "释放原因"),
    "revision_reason": ("revision_reason", "补正原因", "修订原因", "修订说明"),
}

_DEVICE_KEYS = {
    "sensor_no": ("sensor_no", "传感器编号", "设备编号", "传感器号", "编号", "sensor_id"),
    "measure_type": ("measure_type", "测量类型", "类型", "测量项", "监测类型"),
    "frequency": ("frequency", "采样频率", "频率", "采样率", "采集频率"),
}

_WRAPPERS = ("values", "payload", "data", "body", "form")


def _pick(data: dict[str, Any], canonical: str, aliases: tuple[str, ...]) -> Any:
    for key in aliases:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def normalize_device(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise BatchError("设备明细必须是对象，且包含传感器编号")
    return {
        "sensor_no": _clean_str(_pick(raw, "sensor_no", _DEVICE_KEYS["sensor_no"])),
        "measure_type": _clean_str(_pick(raw, "measure_type", _DEVICE_KEYS["measure_type"])),
        "frequency": _clean_str(_pick(raw, "frequency", _DEVICE_KEYS["frequency"])),
    }


def normalize_batch(raw: Any) -> dict[str, Any]:
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump()
    if not isinstance(raw, dict):
        raise BatchError("申报内容必须是 JSON 对象")
    data = dict(raw)
    for wrap in _WRAPPERS:
        inner = data.get(wrap)
        if isinstance(inner, dict):
            merged = dict(inner)
            for key, value in data.items():
                if key not in _WRAPPERS and key not in merged:
                    merged[key] = value
            data = merged
            break
    devices_raw = _pick(data, "devices", _TOP_KEYS["devices"]) or []
    if isinstance(devices_raw, dict):
        devices_raw = [devices_raw]
    if not isinstance(devices_raw, list):
        raise BatchError("设备列表必须是数组")
    return {
        "sheet_no": _clean_str(_pick(data, "sheet_no", _TOP_KEYS["sheet_no"])),
        "segment": _clean_str(_pick(data, "segment", _TOP_KEYS["segment"])),
        "constructor": _clean_str(_pick(data, "constructor", _TOP_KEYS["constructor"])),
        "note": _clean_str(_pick(data, "note", _TOP_KEYS["note"])),
        "devices": [normalize_device(d) for d in devices_raw],
    }


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

_OUTCOME_LABELS = {
    "registered": "已登记",
    "already_registered": "本单已登记（重交跳过，未复制）",
    "conflict": "冲突·需补正",
}

_DECISION_LABELS = {
    "included": "纳入首轮计划",
    "excluded_conflict": "未纳入·安装关系冲突待补正",
    "excluded_frequency": "未纳入·缺少采样频率",
    "excluded_not_registered": "未纳入·本单验收关系缺失",
}


def _item_result(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "sensor_no": row["sensor_no"],
        "measure_type": row["measure_type"] or "",
        "frequency": row["frequency"] or "",
        "frequency_ok": bool(row["frequency_ok"]),
        "outcome": row["outcome"],
        "outcome_label": row["outcome_label"] or _OUTCOME_LABELS.get(row["outcome"], row["outcome"]),
        "relation_id": row["relation_id"],
        "sensor_entry_id": row["sensor_entry_id"],
        "original_sheet_no": row["original_sheet_no"] or "",
        "original_segment": row["original_segment"] or "",
        "reason": row["reason"] or "",
        "detail": row["detail"] or "",
    }


def public_submission(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    items = [
        _item_result(r)
        for r in conn.execute(
            "SELECT * FROM install_submission_items WHERE submission_no=? ORDER BY id",
            (row["submission_no"],),
        )
    ]
    try:
        payload = json.loads(row["payload"])
    except (ValueError, TypeError):
        payload = {}
    try:
        summary = json.loads(row["summary"])
    except (ValueError, TypeError):
        summary = {}
    return {
        "submission_no": row["submission_no"],
        "sheet_no": row["sheet_no"],
        "kind": row["kind"],
        "kind_label": row["kind_label"],
        "constructor": row["constructor"],
        "note": row["note"],
        "created_at": row["created_at"],
        "summary": summary,
        "payload": payload,
        "items": items,
    }


def public_relation(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "relation_id": row["id"],
        "sensor_no": row["sensor_no"],
        "sheet_no": row["sheet_no"],
        "segment": row["segment"],
        "measure_type": row["measure_type"],
        "frequency": row["frequency"],
        "constructor": row["constructor"],
        "status": row["status"],
        "created_at": row["created_at"],
        "released_at": row["released_at"],
        "release_reason": row["release_reason"],
    }


def _interval_text(frequency: str) -> str:
    """把采样频率换算成采集间隔描述；无法解析时原样保留频率。"""
    match = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(?:Hz|HZ|hz|赫兹)?\s*$", frequency or "")
    if not match:
        return frequency
    hz = float(match.group(1))
    if hz <= 0:
        return frequency
    interval = 1.0 / hz
    interval_text = f"{interval:g}s"
    return f"{interval_text}（采样频率 {frequency.strip()}）"


def public_issue(conn: sqlite3.Connection, row: sqlite3.Row, *, replayed: bool = False) -> dict[str, Any]:
    items = [
        {
            "sensor_no": r["sensor_no"],
            "included": bool(r["included"]),
            "decision": r["decision"],
            "decision_label": r["decision_label"] or _DECISION_LABELS.get(r["decision"], r["decision"]),
            "frequency": r["frequency"] or "",
            "interval": _interval_text(r["frequency"]) if r["included"] and r["frequency"] else "",
            "reason": r["reason"],
            "original_sheet_no": r["original_sheet_no"] or "",
            "original_segment": r["original_segment"] or "",
        }
        for r in conn.execute(
            "SELECT * FROM collection_issue_items WHERE issue_no=? ORDER BY id",
            (row["issue_no"],),
        )
    ]
    included = [it["sensor_no"] for it in items if it["included"]]
    excluded = [
        {
            "sensor_no": it["sensor_no"],
            "decision": it["decision"],
            "reason": it["reason"],
            "original_sheet_no": it["original_sheet_no"],
            "original_segment": it["original_segment"],
        }
        for it in items if not it["included"]
    ]
    return {
        "ok": True,
        "issue_no": row["issue_no"],
        "sheet_no": row["sheet_no"],
        "round": row["round"],
        "round_label": row["round_label"],
        "status": row["status"],
        "based_on_issue_no": row["based_on_issue_no"],
        "operator": row["operator"],
        "note": row["note"],
        "revision_reason": row["revision_reason"],
        "created_at": row["created_at"],
        "replayed": replayed,
        "plan_entry_id": row["plan_entry_id"],
        "included_sensors": included,
        "excluded": excluded,
        "items": items,
        "receipt": {
            "receipt_no": row["issue_no"],
            "linked_install_sheet_no": row["sheet_no"],
            "round": row["round"],
            "round_label": row["round_label"],
            "issued_at": row["created_at"],
            "included_count": len(included),
            "excluded_count": len(excluded),
        },
        "message": _issue_message(row, included, excluded, replayed),
    }


def _issue_message(row: sqlite3.Row, included: list[str], excluded: list[dict[str, Any]],
                   replayed: bool) -> str:
    head = "回执原样返回（核对结果未变化，未重复发行）" if replayed else f"{row['round_label']}已办理"
    parts = [f"{head}：回执 {row['issue_no']} 关联原安装单 {row['sheet_no']}。"]
    if included:
        parts.append("已纳入首轮计划设备：" + "、".join(included) + "。")
    for ex in excluded:
        if ex["decision"] == "excluded_conflict":
            parts.append(
                f"{ex['sensor_no']} 未纳入：与原安装单 {ex['original_sheet_no']}"
                f"（桥段 {ex['original_segment']}）的活动安装关系冲突，需补正后重交。"
            )
        elif ex["decision"] == "excluded_frequency":
            parts.append(f"{ex['sensor_no']} 未纳入：缺少采样频率，需分别补全。")
        else:
            parts.append(f"{ex['sensor_no']} 未纳入：{ex['reason']}")
    if not included and not excluded:
        parts.append("本单没有可发行设备。")
    return "".join(parts)


def public_sheet(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    items = [
        {
            "sensor_no": r["sensor_no"],
            "measure_type": r["measure_type"],
            "frequency": r["frequency"],
            "frequency_ok": bool((r["frequency"] or "").strip()),
            "seq": r["seq"],
        }
        for r in conn.execute(
            "SELECT * FROM install_sheet_items WHERE sheet_no=? ORDER BY seq,id",
            (row["sheet_no"],),
        )
    ]
    submissions = [
        public_submission(conn, s)
        for s in conn.execute(
            "SELECT * FROM install_submissions WHERE sheet_no=? ORDER BY id",
            (row["sheet_no"],),
        )
    ]
    issues = [
        {
            "issue_no": i["issue_no"],
            "round": i["round"],
            "round_label": i["round_label"],
            "status": i["status"],
            "based_on_issue_no": i["based_on_issue_no"],
            "created_at": i["created_at"],
            "included_sensors": json.loads(i["included_sensors"] or "[]"),
            "excluded_sensors": json.loads(i["excluded_sensors"] or "[]"),
            "plan_entry_id": i["plan_entry_id"],
        }
        for i in conn.execute(
            "SELECT * FROM collection_issues WHERE sheet_no=? ORDER BY round,id",
            (row["sheet_no"],),
        )
    ]
    return {
        "id": row["id"],
        "sheet_no": row["sheet_no"],
        "segment": row["segment"],
        "constructor": row["constructor"],
        "note": row["note"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "items": items,
        "submissions": submissions,
        "submission_count": len(submissions),
        "issues": issues,
        "issue_count": len(issues),
    }


# ---------------------------------------------------------------------------
# 传感器登记视图同步（写入既有 sensor 模块，便于 /api/sensor 与契约测试看到）
# ---------------------------------------------------------------------------

def _sync_sensor_registry(result: dict[str, Any], sheet_no: str, segment: str,
                          constructor: str, submission_no: str) -> None:
    """新登记关系同步一条已确认的传感器记录；失败不影响验收主事务结果。"""
    try:
        from app.services import service_for

        sensor_service = service_for("sensor")
        sensor_no = result["sensor_no"]
        existing = next(
            (
                r for r in store.rows("sensor")
                if r.get("传感器编号") == sensor_no and r.get("status") != "已撤回"
            ),
            None,
        )
        if existing is not None:
            result["sensor_entry_id"] = existing.get("id")
            result["sensor_status"] = existing.get("status")
            return
        entry, missing = sensor_service.create_entry(
            {
                "传感器编号": sensor_no,
                "安装桥段": segment,
                "测量类型": result.get("measure_type") or "未填写",
                "采样频率": result.get("frequency") or "",
                "登记编号": sheet_no,
                "负责人": constructor or "施工员",
                "生效版本": "1",
                "备注说明": f"安装验收单 {sheet_no} 批量申报登记（提交 {submission_no}）",
            }
        )
        if missing or entry is None:
            logger.warning("传感器 %s 同步登记缺失字段：%s", sensor_no, missing)
            return
        confirmed, _msg = sensor_service.run_action(entry["id"], "注册传感器")
        result["sensor_entry_id"] = entry["id"]
        result["sensor_status"] = (confirmed or entry).get("status")
    except Exception:  # pragma: no cover - 审计/视图同步为辅助路径
        logger.exception("同步传感器登记失败 sensor=%s sheet=%s", result.get("sensor_no"), sheet_no)


def _withdraw_sensor_registry(sensor_no: str, sheet_no: str, reason: str) -> list[int]:
    """补正释放旧关系时，把对应验收单登记的传感器记录撤回。"""
    withdrawn: list[int] = []
    try:
        from app.services import service_for

        sensor_service = service_for("sensor")
        for row in store.rows("sensor"):
            if (
                row.get("传感器编号") == sensor_no
                and row.get("登记编号") == sheet_no
                and row.get("status") != "已撤回"
            ):
                _entry, _msg = sensor_service.run_action(row["id"], "撤回记录")
                withdrawn.append(row["id"])
    except Exception:  # pragma: no cover
        logger.exception("撤回传感器登记失败 sensor=%s sheet=%s", sensor_no, sheet_no)
    return withdrawn


def _record_event(event_type: str, link: str, description: str, operator: str) -> None:
    try:
        from app.services import service_for

        event_service = service_for("event_log")
        entry, missing = event_service.create_entry(
            {
                "事件类型": event_type,
                "涉及链路": link,
                "事件描述": description,
                "记录时刻": _now(),
                "登记编号": link,
                "负责人": operator or "施工员",
            }
        )
        if entry and not missing:
            event_service.run_action(entry["id"], "归档事件")
    except Exception:  # pragma: no cover
        logger.exception("事件归档失败 %s %s", event_type, link)


# ---------------------------------------------------------------------------
# 核心用例 1：整张验收单批量申报（首报 / 补正重交同一单号）
# ---------------------------------------------------------------------------

def submit_acceptance(raw: Any) -> dict[str, Any]:
    data = normalize_batch(raw)
    sheet_no = data["sheet_no"]
    segment = data["segment"]
    devices = data["devices"]
    constructor = data["constructor"]
    note = data["note"]

    if not sheet_no:
        raise BatchError("缺少验收单号：请提供 sheet_no（验收单号/安装单号/申请单号）")
    if not devices:
        raise BatchError(f"验收单 {sheet_no} 缺少设备明细：devices 至少包含一台设备")
    for index, device in enumerate(devices, start=1):
        if not device["sensor_no"]:
            raise BatchError(f"第 {index} 台设备缺少传感器编号")
    seen: set[str] = set()
    for device in devices:
        if device["sensor_no"] in seen:
            raise BatchError(f"同一验收单内传感器编号重复：{device['sensor_no']}")
        seen.add(device["sensor_no"])

    now = _now()
    with db(write=True) as conn:
        sheet = conn.execute(
            "SELECT * FROM install_sheets WHERE sheet_no=?", (sheet_no,)
        ).fetchone()
        if sheet is None:
            if not segment:
                raise BatchError(f"新验收单 {sheet_no} 缺少安装桥段 segment")
            kind, kind_label = "original", "原始申报"
            sheet_cur = conn.execute(
                "INSERT INTO install_sheets(sheet_no,segment,constructor,note,status,"
                "created_at,updated_at) VALUES(?,?,?,?, '已申报', ?, ?)",
                (sheet_no, segment, constructor, note, now, now),
            )
            sheet_id = sheet_cur.lastrowid
        else:
            kind, kind_label = "correction", "补正重交"
            sheet_id = sheet["id"]
            if segment and segment != sheet["segment"]:
                raise BatchError(
                    f"验收单 {sheet_no} 原登记桥段为 {sheet['segment']}，"
                    f"重交不能改为 {segment}；桥段有误请先补正原单或另开验收单"
                )
            segment = sheet["segment"]
            if not constructor:
                constructor = sheet["constructor"]

        submission_no = _new_no("SUB")
        for seq, device in enumerate(devices, start=1):
            conn.execute(
                "INSERT INTO install_sheet_items(sheet_no,sensor_no,measure_type,frequency,seq)"
                " VALUES(?,?,?,?,?) ON CONFLICT(sheet_no,sensor_no) DO UPDATE SET"
                " measure_type=excluded.measure_type, frequency=excluded.frequency,"
                " seq=excluded.seq",
                (sheet_no, device["sensor_no"], device["measure_type"],
                 device["frequency"], seq),
            )

        results: list[dict[str, Any]] = []
        counts = {"registered": 0, "already_registered": 0, "conflict": 0,
                  "frequency_missing": 0}
        for device in devices:
            sensor_no = device["sensor_no"]
            frequency = device["frequency"]
            frequency_ok = bool(frequency)
            if not frequency_ok:
                counts["frequency_missing"] += 1

            active = conn.execute(
                "SELECT * FROM install_relations WHERE sensor_no=? AND status='active'",
                (sensor_no,),
            ).fetchone()
            result: dict[str, Any] = {
                "sensor_no": sensor_no,
                "measure_type": device["measure_type"],
                "frequency": frequency,
                "frequency_ok": frequency_ok,
                "relation_id": None,
                "sensor_entry_id": None,
                "original_sheet_no": "",
                "original_segment": "",
                "reason": "",
                "detail": "",
            }

            if active is not None and active["sheet_no"] == sheet_no:
                # 重交原验收申请：本单已登记的设备只做幂等确认，绝不复制。
                counts["already_registered"] += 1
                result.update(
                    outcome="already_registered",
                    outcome_label=_OUTCOME_LABELS["already_registered"],
                    relation_id=active["id"],
                    reason=(
                        f"传感器 {sensor_no} 已由本验收单 {sheet_no} 在桥段 {segment} "
                        f"登记活动安装关系，本次补正重交幂等跳过，不重复登记。"
                    ),
                    detail="idempotent_replay",
                )
            elif active is not None:
                counts["conflict"] += 1
                original_sheet = active["sheet_no"]
                original_segment = active["segment"]
                result.update(
                    outcome="conflict",
                    outcome_label=_OUTCOME_LABELS["conflict"],
                    original_sheet_no=original_sheet,
                    original_segment=original_segment,
                    reason=(
                        f"传感器 {sensor_no} 已由另一安装验收单 {original_sheet}"
                        f"（桥段 {original_segment}）登记活动安装关系；同一编号只能有"
                        f"一个活动安装关系。请补正原安装单 {original_sheet}（撤销或更正"
                        f"该安装关系）后，重新提交原验收申请 {sheet_no}。"
                    ),
                    detail="active_relation_conflict",
                )
            else:
                counts["registered"] += 1
                cur = conn.execute(
                    "INSERT INTO install_relations(sensor_no,sheet_no,segment,"
                    "measure_type,frequency,constructor,status,created_at)"
                    " VALUES(?,?,?,?,?,?,'active',?)",
                    (sensor_no, sheet_no, segment, device["measure_type"],
                     frequency, constructor, now),
                )
                result["relation_id"] = cur.lastrowid
                result.update(
                    outcome="registered",
                    outcome_label=_OUTCOME_LABELS["registered"],
                    reason=(
                        f"传感器 {sensor_no} 已按验收单 {sheet_no} 在桥段 {segment} "
                        f"登记唯一活动安装关系。"
                    ),
                    detail="new_relation",
                )

            conn.execute(
                "INSERT INTO install_submission_items(submission_no,sheet_no,sensor_no,"
                "measure_type,frequency,frequency_ok,outcome,outcome_label,relation_id,"
                "sensor_entry_id,original_sheet_no,original_segment,reason,detail)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (submission_no, sheet_no, sensor_no, device["measure_type"], frequency,
                 1 if frequency_ok else 0, result["outcome"], result["outcome_label"],
                 result["relation_id"], None, result["original_sheet_no"],
                 result["original_segment"], result["reason"], result["detail"]),
            )
            results.append(result)

        if counts["conflict"] and (counts["registered"] + counts["already_registered"]):
            status = "部分通过·待补正"
        elif counts["conflict"]:
            status = "冲突·待补正"
        else:
            status = "验收通过·已登记"

        summary = {
            "devices": len(devices),
            "registered": counts["registered"],
            "already_registered": counts["already_registered"],
            "conflict": counts["conflict"],
            "frequency_missing": counts["frequency_missing"],
        }
        conn.execute(
            "INSERT INTO install_submissions(submission_no,sheet_no,kind,kind_label,"
            "constructor,note,payload,summary,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (submission_no, sheet_no, kind, kind_label, constructor, note,
             json.dumps(data, ensure_ascii=False),
             json.dumps(summary, ensure_ascii=False), now),
        )
        conn.execute(
            "UPDATE install_sheets SET status=?, constructor=?, note=?, updated_at=? "
            "WHERE sheet_no=?",
            (status, constructor, note if note else (sheet["note"] if sheet else ""),
             now, sheet_no),
        )

    # 事务提交后同步传感器登记视图（仅新登记的关系）。
    for result in results:
        if result["outcome"] == "registered":
            _sync_sensor_registry(result, sheet_no, segment, constructor, submission_no)
        elif result["outcome"] == "already_registered":
            existing = next(
                (
                    r for r in store.rows("sensor")
                    if r.get("传感器编号") == result["sensor_no"]
                    and r.get("登记编号") == sheet_no
                    and r.get("status") != "已撤回"
                ),
                None,
            )
            if existing is not None:
                result["sensor_entry_id"] = existing.get("id")
                result["sensor_status"] = existing.get("status")

    conflicts = [r for r in results if r["outcome"] == "conflict"]
    if conflicts:
        conflict_text = "；".join(
            f"{r['sensor_no']}→原安装单 {r['original_sheet_no']}（{r['original_segment']}）"
            for r in conflicts
        )
        message = (
            f"验收单 {sheet_no} {kind_label}已受理：{summary['registered']} 台新登记、"
            f"{summary['already_registered']} 台本单已登记跳过、{summary['conflict']} 台冲突"
            f"待补正（{conflict_text}）。"
        )
    else:
        message = (
            f"验收单 {sheet_no} {kind_label}已受理：{summary['devices']} 台设备全部核对通过"
            f"（新登记 {summary['registered']}、幂等跳过 {summary['already_registered']}）。"
        )
    if summary["frequency_missing"]:
        message += f" 注意：{summary['frequency_missing']} 台设备缺少采样频率，发行首轮计划时将逐条排除。"

    return {
        "ok": True,
        "id": sheet_id,
        "sheet_id": sheet_id,
        "submission_no": submission_no,
        "sheet_no": sheet_no,
        "kind": kind,
        "kind_label": kind_label,
        "segment": segment,
        "constructor": constructor,
        "note": note,
        "status": status,
        "summary": summary,
        "items": results,
        "conflicts": [
            {
                "sensor_no": r["sensor_no"],
                "original_sheet_no": r["original_sheet_no"],
                "original_segment": r["original_segment"],
                "reason": r["reason"],
            }
            for r in conflicts
        ],
        "message": message,
    }


# 直观别名，便于不同调用方/测试按领域动词引用。
submit_sheet = submit_acceptance
create_acceptance_sheet = submit_acceptance
batch_submit = submit_acceptance
submit_batch = submit_acceptance


def resubmit_sheet(sheet_no: str, devices: list[dict[str, Any]] | None = None,
                   *, note: str = "", constructor: str = "") -> dict[str, Any]:
    """重交原验收申请：未带设备明细时沿用本单最近一次申报的设备清单。"""
    with db() as conn:
        sheet = conn.execute(
            "SELECT * FROM install_sheets WHERE sheet_no=?", (sheet_no,)
        ).fetchone()
        if sheet is None:
            raise NotFoundError(f"安装验收单 {sheet_no} 不存在，无法重交")
        if devices is None:
            devices = [
                {"sensor_no": r["sensor_no"], "measure_type": r["measure_type"],
                 "frequency": r["frequency"]}
                for r in conn.execute(
                    "SELECT * FROM install_sheet_items WHERE sheet_no=? ORDER BY seq,id",
                    (sheet_no,),
                )
            ]
    payload: dict[str, Any] = {
        "sheet_no": sheet_no,
        "segment": sheet["segment"],
        "devices": devices,
    }
    if note:
        payload["note"] = note
    if constructor:
        payload["constructor"] = constructor
    return submit_acceptance(payload)


# ---------------------------------------------------------------------------
# 核心用例 2：补正——释放/撤销旧的活动安装关系
# ---------------------------------------------------------------------------

def release_relation(relation_id: int | None = None, *, sensor_no: str = "",
                     sheet_no: str = "", reason: str = "", operator: str = "") -> dict[str, Any]:
    if relation_id is None and not sensor_no:
        raise BatchError("释放安装关系需要 relation_id 或 sensor_no")
    now = _now()
    with db(write=True) as conn:
        if relation_id is not None:
            row = conn.execute(
                "SELECT * FROM install_relations WHERE id=?", (relation_id,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM install_relations WHERE sensor_no=? AND status='active'"
                + (" AND sheet_no=?" if sheet_no else ""),
                (sensor_no, sheet_no) if sheet_no else (sensor_no,),
            ).fetchone()
        if row is None:
            raise NotFoundError(
                f"未找到活动安装关系（relation_id={relation_id}, sensor_no={sensor_no}, "
                f"sheet_no={sheet_no}）"
            )
        if row["status"] != "active":
            raise BatchError(f"关系 {row['id']} 已释放，不能重复补正")
        conn.execute(
            "UPDATE install_relations SET status='released', released_at=?, release_reason=? "
            "WHERE id=?",
            (now, reason or "补正原安装单：撤销/更正该活动安装关系", row["id"]),
        )
        updated = conn.execute(
            "SELECT * FROM install_relations WHERE id=?", (row["id"],)
        ).fetchone()
        relation = public_relation(updated)
        target_sensor = row["sensor_no"]
        target_sheet = row["sheet_no"]
    withdrawn = _withdraw_sensor_registry(target_sensor, target_sheet, reason)
    _record_event(
        "安装关系补正",
        target_sheet,
        f"补正释放传感器 {target_sensor} 在安装单 {target_sheet}（桥段 {row['segment']}）"
        f"的活动安装关系；原因：{reason or '未填写'}；操作人：{operator or '未填写'}。",
        operator,
    )
    relation["sensor_entry_withdrawn_ids"] = withdrawn
    relation["message"] = (
        f"已补正：传感器 {target_sensor} 与原安装单 {target_sheet}"
        f"（桥段 {row['segment']}）的活动安装关系已释放，可重交对应验收申请。"
    )
    return relation


revoke_relation = release_relation
correct_sensor = release_relation


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def list_sheets(*, segment: str | None = None, status: str | None = None,
                keyword: str | None = None, page: int = 1, size: int = 20) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if segment:
        clauses.append("segment LIKE ?")
        params.append(f"%{segment.strip()}%")
    if status:
        clauses.append("status = ?")
        params.append(status.strip())
    if keyword:
        clauses.append("(sheet_no LIKE ? OR constructor LIKE ?)")
        params.extend([f"%{keyword.strip()}%", f"%{keyword.strip()}%"])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with db() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM install_sheets{where}", params
        ).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM install_sheets{where} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, size, (page - 1) * size],
        ).fetchall()
        items = [public_sheet(conn, r) for r in rows]
    return {"items": items, "total": total, "page": page, "size": size}


def get_sheet(sheet_no: str) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM install_sheets WHERE sheet_no=?", (sheet_no,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"安装验收单 {sheet_no} 不存在")
        return public_sheet(conn, row)


def list_submissions(sheet_no: str | None = None) -> list[dict[str, Any]]:
    with db() as conn:
        if sheet_no:
            rows = conn.execute(
                "SELECT * FROM install_submissions WHERE sheet_no=? ORDER BY id DESC",
                (sheet_no,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM install_submissions ORDER BY id DESC LIMIT 200"
            ).fetchall()
        return [public_submission(conn, r) for r in rows]


def get_submission(submission_no: str) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM install_submissions WHERE submission_no=?", (submission_no,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"申报记录 {submission_no} 不存在")
        return public_submission(conn, row)


def list_relations(*, sensor_no: str | None = None, sheet_no: str | None = None,
                   segment: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (("sensor_no", sensor_no), ("sheet_no", sheet_no),
                          ("segment", segment), ("status", status)):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value.strip())
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with db() as conn:
        rows = conn.execute(
            f"SELECT * FROM install_relations{where} ORDER BY id DESC LIMIT 500", params
        ).fetchall()
        return [public_relation(r) for r in rows]


def list_issues(sheet_no: str | None = None) -> list[dict[str, Any]]:
    with db() as conn:
        if sheet_no:
            rows = conn.execute(
                "SELECT * FROM collection_issues WHERE sheet_no=? ORDER BY round,id",
                (sheet_no,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM collection_issues ORDER BY id DESC LIMIT 200"
            ).fetchall()
        return [public_issue(conn, r) for r in rows]


def get_issue(issue_no: str) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM collection_issues WHERE issue_no=?", (issue_no,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"发行回执 {issue_no} 不存在")
        return public_issue(conn, row)


def feature_overview() -> dict[str, Any]:
    with db() as conn:
        def count(sql: str, *params: Any) -> int:
            return conn.execute(sql, params).fetchone()["c"]
        return {
            "ok": True,
            "feature": "安装验收单批量申报与首轮采集发行",
            "sheets": count("SELECT COUNT(*) c FROM install_sheets"),
            "submissions": count("SELECT COUNT(*) c FROM install_submissions"),
            "original_submissions": count(
                "SELECT COUNT(*) c FROM install_submissions WHERE kind='original'"),
            "correction_submissions": count(
                "SELECT COUNT(*) c FROM install_submissions WHERE kind='correction'"),
            "active_relations": count(
                "SELECT COUNT(*) c FROM install_relations WHERE status='active'"),
            "released_relations": count(
                "SELECT COUNT(*) c FROM install_relations WHERE status='released'"),
            "issues": count("SELECT COUNT(*) c FROM collection_issues"),
            "first_round_issues": count(
                "SELECT COUNT(*) c FROM collection_issues WHERE round=1"),
            "revision_issues": count(
                "SELECT COUNT(*) c FROM collection_issues WHERE round>1"),
        }


# ---------------------------------------------------------------------------
# 核心用例 3：采集计划逐条核对验收结果，办理首轮/修订发行
# ---------------------------------------------------------------------------

def _decide_item(conn: sqlite3.Connection, item: sqlite3.Row, sheet: sqlite3.Row) -> dict[str, Any]:
    sensor_no = item["sensor_no"]
    frequency = (item["frequency"] or "").strip()
    rel = conn.execute(
        "SELECT * FROM install_relations WHERE sensor_no=? AND status='active'",
        (sensor_no,),
    ).fetchone()
    decision: dict[str, Any] = {
        "sensor_no": sensor_no,
        "measure_type": item["measure_type"] or "",
        "frequency": frequency,
        "included": False,
        "decision": "",
        "reason": "",
        "original_sheet_no": "",
        "original_segment": "",
        "blockers": [],
    }
    if rel is not None and rel["sheet_no"] != sheet["sheet_no"]:
        decision["decision"] = "excluded_conflict"
        decision["original_sheet_no"] = rel["sheet_no"]
        decision["original_segment"] = rel["segment"]
        decision["blockers"].append(
            f"活动安装关系属于另一安装单 {rel['sheet_no']}（桥段 {rel['segment']}），"
            f"与本单 {sheet['sheet_no']}（桥段 {sheet['segment']}）冲突，需补正原安装单"
        )
    elif rel is None:
        decision["decision"] = "excluded_not_registered"
        decision["blockers"].append("本单下没有该设备的活动安装关系，安装验收结果未确认")
    if not frequency:
        if decision["decision"] == "":
            decision["decision"] = "excluded_frequency"
        decision["blockers"].append("缺少采样频率，无法分别编排采集间隔")
    if decision["decision"] == "":
        decision["included"] = True
        decision["decision"] = "included"
        decision["reason"] = (
            f"安装批验收逐条核对通过：活动安装关系归属本单 {sheet['sheet_no']}"
            f"（桥段 {sheet['segment']}），采样频率 {frequency} 有效，纳入本轮采集计划。"
        )
    else:
        decision["reason"] = (
            f"设备 {sensor_no} 未纳入本轮计划：" + "；".join(decision["blockers"]) + "。"
        )
    return decision


def _create_periodic_plan(sheet: sqlite3.Row, round_no: int, round_label: str,
                          issue_no: str, included: list[dict[str, Any]],
                          operator: str, revision_reason: str) -> int | None:
    """把发行结果落成既有 periodic（采集计划）模块的一条已确认计划。

    每一轮发行都新建一条计划记录（登记编号=回执号、生效版本=轮次），
    绝不更新历史轮次的计划。
    """
    from app.services import service_for

    periodic_service = service_for("periodic")
    sensor_list = "、".join(d["sensor_no"] for d in included)
    if included:
        interval = "；".join(
            f"{d['sensor_no']}={_interval_text(d['frequency'])}" for d in included
        )
    else:
        interval = "无纳入设备"
    now = _now()
    values = {
        "计划名称": f"{sheet['segment']}桥段{round_label}采集计划（{sheet['sheet_no']}）",
        "传感器列表": sensor_list or "（无）",
        "采集间隔": interval,
        "起止时段": f"{now[:10]} 起按发行回执执行",
        "登记编号": issue_no,
        "负责人": operator or sheet["constructor"] or "施工员",
        "生效版本": f"R{round_no}",
        "备注说明": (
            f"发行回执 {issue_no} 关联原安装单 {sheet['sheet_no']}；{round_label}；"
            f"纳入 {len(included)} 台：{sensor_list or '无'}。"
            + (f"修订原因：{revision_reason}" if revision_reason else "")
        ),
    }
    entry, missing = periodic_service.create_entry(values)
    if missing or entry is None:
        logger.warning("首轮采集计划写入 periodic 失败：%s", missing)
        return None
    periodic_service.run_action(entry["id"], "启动计划")
    return entry["id"]


def issue_for_sheet(raw: Any = None, sheet_no: str = "", *, operator: str = "",
                    note: str = "", revision_reason: str = "") -> dict[str, Any]:
    if isinstance(raw, dict):
        data = normalize_batch(raw) if any(k in raw for k in
                                           ("devices", "设备列表", "设备清单")) else raw
        sheet_no = sheet_no or _clean_str(_pick(raw, "sheet_no", _TOP_KEYS["sheet_no"]))
        operator = operator or _clean_str(_pick(raw, "operator", _TOP_KEYS["operator"]))
        note = note or _clean_str(_pick(raw, "note", _TOP_KEYS["note"]))
        revision_reason = revision_reason or _clean_str(
            _pick(raw, "revision_reason", _TOP_KEYS["revision_reason"]))
    elif isinstance(raw, str) and not sheet_no:
        sheet_no = raw
    if not sheet_no:
        raise BatchError("发行首轮计划需要 sheet_no（验收单号/安装单号）")

    now = _now()
    with db(write=True) as conn:
        sheet = conn.execute(
            "SELECT * FROM install_sheets WHERE sheet_no=?", (sheet_no,)
        ).fetchone()
        if sheet is None:
            raise NotFoundError(f"安装验收单 {sheet_no} 不存在，无法发行采集计划")
        items = conn.execute(
            "SELECT * FROM install_sheet_items WHERE sheet_no=? ORDER BY seq,id",
            (sheet_no,),
        ).fetchall()
        if not items:
            raise BatchError(f"验收单 {sheet_no} 没有设备明细，无法发行")

        decisions = [_decide_item(conn, item, sheet) for item in items]
        signature = json.dumps(
            [[d["sensor_no"], d["decision"], d["original_sheet_no"], d["frequency"]]
             for d in decisions],
            ensure_ascii=False, sort_keys=True,
        )
        latest = conn.execute(
            "SELECT * FROM collection_issues WHERE sheet_no=? ORDER BY round DESC,id DESC LIMIT 1",
            (sheet_no,),
        ).fetchone()
        if latest is not None and latest["decision_signature"] == signature:
            # 核对结果没有变化：返回原回执，不新增轮次、不触碰已发出的采集。
            return public_issue(conn, latest, replayed=True)

        round_no = (latest["round"] if latest else 0) + 1
        round_label = "首轮发行" if round_no == 1 else f"修订发行（第{round_no}轮）"
        issue_no = _new_no("ISSUE")
        included = [d for d in decisions if d["included"]]
        excluded = [d for d in decisions if not d["included"]]

        plan_entry_id = _create_periodic_plan(
            sheet, round_no, round_label, issue_no, included,
            operator or sheet["constructor"], revision_reason or note,
        )

        conn.execute(
            "INSERT INTO collection_issues(issue_no,sheet_no,round,round_label,status,"
            "based_on_issue_no,operator,note,revision_reason,decision_signature,"
            "included_sensors,excluded_sensors,plan_entry_id,created_at)"
            " VALUES(?,?,?,?,'已发行',?,?,?,?,?,?,?,?,?)",
            (issue_no, sheet_no, round_no, round_label,
             latest["issue_no"] if latest else "", operator or sheet["constructor"],
             note, revision_reason, signature,
             json.dumps([d["sensor_no"] for d in included], ensure_ascii=False),
             json.dumps([d["sensor_no"] for d in excluded], ensure_ascii=False),
             plan_entry_id, now),
        )
        for d in decisions:
            conn.execute(
                "INSERT INTO collection_issue_items(issue_no,sensor_no,included,decision,"
                "decision_label,frequency,reason,original_sheet_no,original_segment)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (issue_no, d["sensor_no"], 1 if d["included"] else 0, d["decision"],
                 _DECISION_LABELS.get(d["decision"], d["decision"]), d["frequency"],
                 d["reason"], d["original_sheet_no"], d["original_segment"]),
            )
        issue_row = conn.execute(
            "SELECT * FROM collection_issues WHERE issue_no=?", (issue_no,)
        ).fetchone()
        result = public_issue(conn, issue_row)

    _record_event(
        "首轮采集发行" if round_no == 1 else "采集计划修订发行",
        issue_no,
        f"{round_label}：回执 {issue_no} 关联安装单 {sheet_no}；纳入 "
        f"{result['included_sensors']}；未纳入 "
        f"{[e['sensor_no'] for e in result['excluded']]}。",
        operator or sheet["constructor"],
    )
    return result


issue_first_round = issue_for_sheet
create_issue = issue_for_sheet
dispatch_first_round = issue_for_sheet


# ---------------------------------------------------------------------------
# HTTP 契约（请求模型同时接受英文键与中文别名）
# ---------------------------------------------------------------------------

class DeviceModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore",
                               str_strip_whitespace=True)
    sensor_no: str = Field(
        min_length=1,
        validation_alias=AliasChoices("sensor_no", "传感器编号", "设备编号", "编号"),
    )
    measure_type: str | None = Field(
        default=None,
        validation_alias=AliasChoices("measure_type", "测量类型", "类型"),
    )
    frequency: str | None = Field(
        default=None,
        validation_alias=AliasChoices("frequency", "采样频率", "频率", "采样率"),
    )


class BatchRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")
    sheet_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("sheet_no", "验收单号", "安装单号", "申请单号", "单据编号"),
    )
    segment: str | None = Field(
        default=None,
        validation_alias=AliasChoices("segment", "安装桥段", "桥段", "段号"),
    )
    constructor: str | None = Field(
        default=None,
        validation_alias=AliasChoices("constructor", "施工员", "负责人", "申报人"),
    )
    note: str | None = Field(
        default=None,
        validation_alias=AliasChoices("note", "备注", "备注说明"),
    )
    devices: list[DeviceModel] = Field(
        default_factory=list,
        validation_alias=AliasChoices("devices", "设备列表", "设备清单", "设备", "明细"),
    )

    @model_validator(mode="before")
    @classmethod
    def unwrap_wrapper(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for wrap in _WRAPPERS:
                inner = data.get(wrap)
                if isinstance(inner, dict):
                    merged = dict(inner)
                    for key, value in data.items():
                        if key not in _WRAPPERS and key not in merged:
                            merged[key] = value
                    return merged
        return data


class IssueRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")
    sheet_no: str | None = Field(
        default=None,
        validation_alias=AliasChoices("sheet_no", "验收单号", "安装单号", "申请单号"),
    )
    operator: str | None = Field(
        default=None,
        validation_alias=AliasChoices("operator", "经办人", "负责人", "施工员"),
    )
    note: str | None = Field(
        default=None,
        validation_alias=AliasChoices("note", "备注", "备注说明"),
    )
    revision_reason: str | None = Field(
        default=None,
        validation_alias=AliasChoices("revision_reason", "补正原因", "修订原因"),
    )


class ResubmitRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")
    devices: list[DeviceModel] | None = Field(
        default=None,
        validation_alias=AliasChoices("devices", "设备列表", "设备清单", "设备", "明细"),
    )
    note: str | None = Field(
        default=None,
        validation_alias=AliasChoices("note", "备注", "备注说明"),
    )
    constructor: str | None = Field(
        default=None,
        validation_alias=AliasChoices("constructor", "施工员", "负责人"),
    )


class ReleaseRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")
    reason: str | None = Field(
        default=None,
        validation_alias=AliasChoices("reason", "补正原因", "原因", "释放原因"),
    )
    operator: str | None = Field(
        default=None,
        validation_alias=AliasChoices("operator", "经办人", "操作人", "负责人"),
    )


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(404, detail=str(exc))
    return HTTPException(422, detail=str(exc))


@router.get("", summary="安装验收批量申报能力说明")
def feature_index() -> dict[str, Any]:
    return {
        "feature": "安装验收单批量申报 → 采集计划首轮发行",
        "endpoints": [
            "POST /sheets 整张验收单批量申报（同单号重交=补正重交，幂等不复制）",
            "GET /sheets 验收单列表",
            "GET /sheets/{sheet_no} 验收单详情（含原始/补正提交历史与发行回执）",
            "POST /sheets/{sheet_no}/resubmit 重交原验收申请",
            "POST /sheets/{sheet_no}/issue 为该单办理首轮/修订发行",
            "GET /submissions 申报记录列表",
            "GET /submissions/{submission_no} 单次提交（原始或补正）逐条结果",
            "GET /relations 活动安装关系",
            "POST /relations/{relation_id}/release 补正释放旧安装关系",
            "POST /sheets/{sheet_no}/items/{sensor_no}/release 补正释放该单某设备关系",
            "POST /issues 按验收单逐条核对并发行首轮计划",
            "GET /issues 发行回执列表",
            "GET /issues/{issue_no} 发行回执详情（逐条纳入/排除原因）",
            "GET /overview 能力计数",
        ],
        "seed_scenario": {
            "conflict_sheet": SEED_ORIGINAL_SHEET,
            "conflict_segment": SEED_ORIGINAL_SEGMENT,
            "conflict_sensor": SEED_CONFLICT_SENSOR,
            "available_sensor": SEED_AVAILABLE_SENSOR,
            "night_plan": SEED_NIGHT_PLAN_NO,
        },
    }


@router.get("/overview", summary="安装验收与发行概览")
def http_overview() -> dict[str, Any]:
    return feature_overview()


@router.post("/sheets", status_code=201, summary="整张安装验收单批量申报")
def http_submit_sheet(payload: BatchRequest) -> dict[str, Any]:
    try:
        return submit_acceptance(payload.model_dump())
    except (BatchError, NotFoundError) as exc:
        raise _http_error(exc) from exc


@router.get("/sheets", summary="安装验收单列表")
def http_list_sheets(segment: str | None = None, status: str | None = None,
                     keyword: str | None = None, page: int = 1, size: int = 20) -> dict[str, Any]:
    return list_sheets(segment=segment, status=status, keyword=keyword, page=page, size=size)


@router.get("/sheets/{sheet_no}", summary="安装验收单详情（含提交历史与回执）")
def http_get_sheet(sheet_no: str) -> dict[str, Any]:
    try:
        return get_sheet(sheet_no)
    except NotFoundError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/sheets/{sheet_no}/resubmit", status_code=201,
             summary="重交原验收申请（补正后幂等核对）")
def http_resubmit(sheet_no: str, payload: ResubmitRequest | None = None) -> dict[str, Any]:
    payload = payload or ResubmitRequest()
    devices = None
    if payload.devices is not None:
        devices = [d.model_dump() for d in payload.devices]
    try:
        return resubmit_sheet(
            sheet_no, devices, note=payload.note or "", constructor=payload.constructor or ""
        )
    except (BatchError, NotFoundError) as exc:
        raise _http_error(exc) from exc


@router.post("/sheets/{sheet_no}/issue", status_code=201,
             summary="按验收单逐条核对并办理首轮/修订发行")
def http_sheet_issue(sheet_no: str, payload: IssueRequest | None = None) -> dict[str, Any]:
    payload = payload or IssueRequest()
    try:
        return issue_for_sheet(
            sheet_no,
            operator=payload.operator or "",
            note=payload.note or "",
            revision_reason=payload.revision_reason or "",
        )
    except (BatchError, NotFoundError) as exc:
        raise _http_error(exc) from exc


@router.get("/submissions", summary="申报记录列表（原始提交与补正）")
def http_list_submissions(sheet_no: str | None = None) -> list[dict[str, Any]]:
    return list_submissions(sheet_no)


@router.get("/submissions/{submission_no}", summary="单次申报的逐条核对结果")
def http_get_submission(submission_no: str) -> dict[str, Any]:
    try:
        return get_submission(submission_no)
    except NotFoundError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.get("/relations", summary="安装关系列表（同一编号仅一个 active）")
def http_list_relations(sensor_no: str | None = None, sheet_no: str | None = None,
                        segment: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    return list_relations(sensor_no=sensor_no, sheet_no=sheet_no, segment=segment, status=status)


@router.post("/relations/{relation_id}/release", summary="补正：释放指定安装关系")
def http_release_relation(relation_id: int, payload: ReleaseRequest | None = None) -> dict[str, Any]:
    payload = payload or ReleaseRequest()
    try:
        return release_relation(
            relation_id, reason=payload.reason or "", operator=payload.operator or ""
        )
    except (BatchError, NotFoundError) as exc:
        raise _http_error(exc) from exc


@router.post("/sheets/{sheet_no}/items/{sensor_no}/release",
             summary="补正：释放某验收单下某设备的活动安装关系")
def http_release_sheet_item(sheet_no: str, sensor_no: str,
                             payload: ReleaseRequest | None = None) -> dict[str, Any]:
    payload = payload or ReleaseRequest()
    try:
        return release_relation(
            sensor_no=sensor_no, sheet_no=sheet_no,
            reason=payload.reason or "", operator=payload.operator or "",
        )
    except (BatchError, NotFoundError) as exc:
        raise _http_error(exc) from exc


@router.post("/issues", status_code=201, summary="逐条核对安装批验收结果并发行首轮计划")
def http_create_issue(payload: IssueRequest) -> dict[str, Any]:
    try:
        return issue_for_sheet(payload.model_dump())
    except (BatchError, NotFoundError) as exc:
        raise _http_error(exc) from exc


@router.get("/issues", summary="发行回执列表")
def http_list_issues(sheet_no: str | None = None) -> list[dict[str, Any]]:
    return list_issues(sheet_no)


@router.get("/issues/{issue_no}", summary="发行回执详情（逐条纳入/排除与原因）")
def http_get_issue(issue_no: str) -> dict[str, Any]:
    try:
        return get_issue(issue_no)
    except NotFoundError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


# 与既有 /api/intake/{模块} 资料登记面保持一致的批量申报别名入口；
# 复用同一个处理函数与 BatchRequest 契约（支持中文键与 values 包装）。
intake_alias_router = APIRouter(prefix="/api/intake", tags=["资料登记-安装验收批量"])
for alias_path in ("/install_acceptance", "/install_sheet"):
    intake_alias_router.add_api_route(
        alias_path,
        http_submit_sheet,
        methods=["POST"],
        status_code=201,
        name=f"intake_install_batch_{alias_path.strip('/')}",
        summary="整张安装验收单批量申报",
    )

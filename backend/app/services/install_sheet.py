"""安装验收单服务适配器：把批量验收领域接入通用资源路由。

专用契约见 ``app.install_feature``（/api/install/...）；这里让
``/api/install_sheet`` 与 ``/api/install_acceptance`` 也能走统一的
列表/登记/动作骨架，动作复用同一套领域用例，保证两条契约行为一致。
"""
from __future__ import annotations

from typing import Any

from app.install_feature import (
    BatchError,
    NotFoundError,
    get_sheet,
    issue_for_sheet,
    list_sheets,
    submit_acceptance,
)
from app.services.base import BaseModuleService


class InstallSheetService(BaseModuleService):
    MODULE = "install_sheet"
    ENTITY = "安装验收单"
    OPERATION_TERM = "批量申报安装验收单"
    LIST_FIELDS = ["sheet_no", "segment", "constructor", "status"]
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER = ["已申报", "部分通过·待补正", "冲突·待补正", "验收通过·已登记"]
    ACTION_RULES = {
        "重交验收单": "补正重交",
        "补正重交": "补正重交",
        "办理首轮发行": "已发行",
        "首轮发行": "已发行",
    }

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        segment = (filters or {}).get("segment")
        result = list_sheets(
            segment=segment,
            status=status or (filters or {}).get("status"),
            keyword=keyword,
            page=page,
            size=size,
        )
        return result["items"], result["total"]

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return self._get_by_id(entry_id)

    @staticmethod
    def _get_by_id(entry_id: int) -> dict[str, Any] | None:
        from app.install_feature import db

        with db() as conn:
            row = conn.execute(
                "SELECT sheet_no FROM install_sheets WHERE id=?", (entry_id,)
            ).fetchone()
            if row is None:
                return None
            return get_sheet(row["sheet_no"])

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        try:
            return submit_acceptance(values), []
        except BatchError as exc:
            return None, [str(exc)]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        sheet = self._get_by_id(entry_id)
        if sheet is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        sheet_no = sheet["sheet_no"]
        if action in ("重交验收单", "补正重交", "重新提交", "重交原验收申请"):
            try:
                result = submit_acceptance({"sheet_no": sheet_no})
                return result, result["message"]
            except BatchError as exc:
                return None, str(exc)
        if action in ("办理首轮发行", "首轮发行", "发行首轮计划", "首轮发行计划"):
            try:
                result = issue_for_sheet(sheet_no)
                return result, result["message"]
            except (BatchError, NotFoundError) as exc:
                return None, str(exc)
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

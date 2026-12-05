"""安装验收单批量申报 → 采集计划首轮发行 的场景契约测试。

与任务叙述同一条业务线：
B2 装 S4/S5；S4 已由另一验收单 IA-B1-007（桥段 B1）登记；S5 可用。
首报部分冲突 → 首轮发行明确 S5 纳入、S4 因原安装单冲突待补正 →
补正释放旧关系并重交原申请（S5 不复制）→ 第二轮修订发行，
首轮回执与已发出的采集保持不变；缺频率设备不进首轮计划。

存储全部指向临时目录，不依赖也不污染 backend/runtime。
"""

import os
import tempfile
import unittest
from pathlib import Path

from app.install_feature import (
    BatchError,
    NotFoundError,
    get_issue,
    get_sheet,
    get_submission,
    issue_for_sheet,
    list_relations,
    list_submissions,
    release_relation,
    resubmit_sheet,
    submit_acceptance,
)
from app.store import store


B2_SHEET = "IA-B2-001"
OTHER_SHEET = "IA-B1-007"


def b2_payload(*, s4_frequency="100Hz", s5_frequency="50Hz", sheet=B2_SHEET):
    return {
        "sheet_no": sheet,
        "segment": "B2",
        "constructor": "施工员-李工",
        "note": "B2 桥段一次验收整组设备",
        "devices": [
            {"sensor_no": "S4", "measure_type": "应变", "frequency": s4_frequency},
            {"sensor_no": "S5", "measure_type": "振动", "frequency": s5_frequency},
        ],
    }


class InstallBatchScenarioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self._old_install_db = os.environ.get("INSTALL_BATCH_DB")
        self._old_workbench_db = os.environ.get("WORKBENCH_DB")
        os.environ["INSTALL_BATCH_DB"] = str(root / "install_batch.sqlite3")
        os.environ["WORKBENCH_DB"] = str(root / "workbench.sqlite3")
        # 让既有 sensor/periodic/event_log 模块也落到临时库。
        import app.store as store_module

        store_module.store.__init__()

    def tearDown(self):
        # 还原进程级全局 store 与环境变量，避免同一 discover 进程里后续
        # 测试模块继续使用已被清理的临时库路径。
        if self._old_install_db is None:
            os.environ.pop("INSTALL_BATCH_DB", None)
        else:
            os.environ["INSTALL_BATCH_DB"] = self._old_install_db
        if self._old_workbench_db is None:
            os.environ.pop("WORKBENCH_DB", None)
        else:
            os.environ["WORKBENCH_DB"] = self._old_workbench_db
        import app.store as store_module

        store_module.store.__init__()
        self.tmp.cleanup()

    def _item_map(self, response):
        return {item["sensor_no"]: item for item in response["items"]}

    def _release_seed_s4(self, reason="S4 实际安装于 B2，原 B1 验收单登记有误，补正撤销"):
        seed = next(
            r for r in list_relations(sensor_no="S4", sheet_no=OTHER_SHEET)
            if r["status"] == "active"
        )
        return release_relation(seed["relation_id"], reason=reason, operator="王监理")

    # -- 预置场景 ---------------------------------------------------------

    def test_seed_s4_active_relation_belongs_to_other_sheet(self):
        rels = list_relations(sensor_no="S4")
        self.assertEqual(len(rels), 1)
        rel = rels[0]
        self.assertEqual(rel["sheet_no"], OTHER_SHEET)
        self.assertEqual(rel["segment"], "B1")
        self.assertEqual(rel["status"], "active")
        # 预置的传感器登记视图同样指向原安装单。
        seed_s4 = next(r for r in store.rows("sensor") if r.get("传感器编号") == "S4")
        self.assertEqual(seed_s4["登记编号"], OTHER_SHEET)
        self.assertEqual(seed_s4["安装桥段"], "B1")

    # -- 首报：S5 登记、S4 冲突并回传原安装单号 ---------------------------

    def test_first_batch_partial_success_reports_original_sheet(self):
        resp = submit_acceptance(b2_payload())

        self.assertEqual(resp["kind"], "original")
        self.assertEqual(resp["kind_label"], "原始申报")
        self.assertEqual(resp["status"], "部分通过·待补正")
        self.assertEqual(
            resp["summary"],
            {"devices": 2, "registered": 1, "already_registered": 0,
             "conflict": 1, "frequency_missing": 0},
        )

        items = self._item_map(resp)
        s4, s5 = items["S4"], items["S5"]
        self.assertEqual(s4["outcome"], "conflict")
        self.assertEqual(s4["original_sheet_no"], OTHER_SHEET)
        self.assertEqual(s4["original_segment"], "B1")
        self.assertIn(OTHER_SHEET, s4["reason"])
        self.assertIn("补正", s4["reason"])
        self.assertEqual(resp["conflicts"][0]["original_sheet_no"], OTHER_SHEET)

        self.assertEqual(s5["outcome"], "registered")
        self.assertIsNotNone(s5["relation_id"])
        self.assertEqual(s5["sensor_status"], "已确认")

        # 关系表：S5 唯一活动关系归属 B2 新单；S4 仍在 B1 原单。
        active = {r["sensor_no"]: (r["sheet_no"], r["segment"])
                  for r in list_relations(status="active")}
        self.assertEqual(active["S5"], (B2_SHEET, "B2"))
        self.assertEqual(active["S4"], (OTHER_SHEET, "B1"))

        # 传感器登记视图：S5 恰好一条已确认记录并关联本单。
        s5_rows = [r for r in store.rows("sensor") if r.get("传感器编号") == "S5"]
        self.assertEqual(len(s5_rows), 1)
        self.assertEqual(s5_rows[0]["status"], "已确认")
        self.assertEqual(s5_rows[0]["登记编号"], B2_SHEET)

    # -- 首轮发行：逐条核对，S5 纳入、S4 说明补正原因 ----------------------

    def test_first_issue_includes_s5_and_explains_s4_conflict(self):
        resp = submit_acceptance(b2_payload())
        issue = issue_for_sheet(B2_SHEET)

        self.assertEqual(issue["round"], 1)
        self.assertEqual(issue["round_label"], "首轮发行")
        self.assertEqual(issue["sheet_no"], B2_SHEET)
        self.assertEqual(issue["receipt"]["linked_install_sheet_no"], B2_SHEET)
        self.assertEqual(issue["included_sensors"], ["S5"])

        decisions = {i["sensor_no"]: i for i in issue["items"]}
        s5_decision = decisions["S5"]
        self.assertTrue(s5_decision["included"])
        self.assertEqual(s5_decision["decision"], "included")
        self.assertIn("0.02s", s5_decision["interval"])  # 50Hz -> 0.02s

        s4_decision = decisions["S4"]
        self.assertFalse(s4_decision["included"])
        self.assertEqual(s4_decision["decision"], "excluded_conflict")
        self.assertEqual(s4_decision["original_sheet_no"], OTHER_SHEET)
        self.assertIn(OTHER_SHEET, s4_decision["reason"])
        self.assertIn("补正", s4_decision["reason"])
        self.assertIn("S5", issue["message"])
        self.assertIn(OTHER_SHEET, issue["message"])

        # 发行同时落成既有采集计划模块的一条已确认计划，回执号即登记编号。
        plan = store.find("periodic", issue["plan_entry_id"])
        self.assertIsNotNone(plan)
        self.assertEqual(plan["登记编号"], issue["issue_no"])
        self.assertEqual(plan["传感器列表"], "S5")
        self.assertEqual(plan["status"], "已确认")

        # 重复办理且核对结果不变：返回原回执，不产生新一轮。
        replay = issue_for_sheet(B2_SHEET)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["issue_no"], issue["issue_no"])

    # -- 补正后重交原申请：S5 不复制，原始/补正结果均可查 ------------------

    def test_correction_resubmit_is_idempotent_for_s5_and_history_queryable(self):
        first = submit_acceptance(b2_payload())
        first_s5_entry = self._item_map(first)["S5"]["sensor_entry_id"]

        released = self._release_seed_s4()
        self.assertEqual(released["status"], "released")
        self.assertIn(4, released["sensor_entry_withdrawn_ids"])  # 预置 S4 传感器行

        # 重交“原验收申请”：同一 sheet_no、同样的整组设备。
        second = submit_acceptance(b2_payload())
        self.assertEqual(second["kind"], "correction")
        self.assertEqual(second["kind_label"], "补正重交")
        self.assertEqual(second["status"], "验收通过·已登记")
        self.assertEqual(
            second["summary"],
            {"devices": 2, "registered": 1, "already_registered": 1,
             "conflict": 0, "frequency_missing": 0},
        )
        items = self._item_map(second)
        self.assertEqual(items["S5"]["outcome"], "already_registered")
        self.assertEqual(
            items["S5"]["relation_id"], self._item_map(first)["S5"]["relation_id"]
        )
        self.assertEqual(items["S4"]["outcome"], "registered")
        self.assertIsNotNone(items["S4"]["relation_id"])

        # S5 没有被复制：传感器视图仍只有一条；活动关系也只有一条。
        s5_sensor_rows = [r for r in store.rows("sensor") if r.get("传感器编号") == "S5"]
        self.assertEqual(len(s5_sensor_rows), 1)
        self.assertEqual(s5_sensor_rows[0]["id"], first_s5_entry)
        self.assertEqual(
            len(list_relations(sensor_no="S5", status="active")), 1
        )

        # S4 新关系落在 B2；旧 B1 关系已释放、旧传感器记录已撤回。
        s4_active = list_relations(sensor_no="S4", status="active")
        self.assertEqual(len(s4_active), 1)
        self.assertEqual((s4_active[0]["sheet_no"], s4_active[0]["segment"]),
                         (B2_SHEET, "B2"))
        s4_sensor_rows = [r for r in store.rows("sensor") if r.get("传感器编号") == "S4"]
        self.assertEqual(
            {(r["登记编号"], r["安装桥段"], r["status"]) for r in s4_sensor_rows},
            {(OTHER_SHEET, "B1", "已撤回"), (B2_SHEET, "B2", "已确认")},
        )

        # 原提交与补正结果均可查：单据详情带完整提交历史。
        sheet = get_sheet(B2_SHEET)
        self.assertEqual(sheet["submission_count"], 2)
        self.assertEqual([s["kind"] for s in sheet["submissions"]],
                         ["original", "correction"])
        original = get_submission(first["submission_no"])
        self.assertEqual(
            {i["sensor_no"]: i["outcome"] for i in original["items"]},
            {"S4": "conflict", "S5": "registered"},
        )
        self.assertEqual(original["payload"]["sheet_no"], B2_SHEET)
        correction = get_submission(second["submission_no"])
        self.assertEqual(
            {i["sensor_no"]: i["outcome"] for i in correction["items"]},
            {"S4": "registered", "S5": "already_registered"},
        )
        self.assertEqual(
            len(list_submissions(sheet_no=B2_SHEET)), 2,
        )

        # 不带明细的重交入口沿用最近一次设备清单，行为一致。
        again = resubmit_sheet(B2_SHEET)
        self.assertEqual(again["kind"], "correction")
        self.assertEqual(again["summary"]["already_registered"], 2)

    # -- 修订发行不得改写首轮已发出的采集 ----------------------------------

    def test_revision_issue_new_round_keeps_round_one_untouched(self):
        submit_acceptance(b2_payload())
        first_issue = issue_for_sheet(B2_SHEET)
        first_snapshot = get_issue(first_issue["issue_no"])
        first_plan = store.find("periodic", first_issue["plan_entry_id"])

        self._release_seed_s4()
        resubmit_sheet(B2_SHEET)
        second_issue = issue_for_sheet(
            B2_SHEET, revision_reason="S4 冲突已补正（IA-B1-007 关系释放）后重交原单"
        )

        self.assertEqual(second_issue["round"], 2)
        self.assertIn("修订发行", second_issue["round_label"])
        self.assertEqual(second_issue["based_on_issue_no"], first_issue["issue_no"])
        self.assertEqual(second_issue["included_sensors"], ["S4", "S5"])
        self.assertEqual(second_issue["excluded"], [])

        # 首轮回执内容原样保留。
        first_after = get_issue(first_issue["issue_no"])
        self.assertEqual(first_after["round"], 1)
        self.assertEqual(first_after["included_sensors"], ["S5"])
        s4_first = next(i for i in first_after["items"] if i["sensor_no"] == "S4")
        self.assertEqual(s4_first["decision"], "excluded_conflict")
        self.assertEqual(
            [i["decision"] for i in first_after["items"]],
            [i["decision"] for i in first_snapshot["items"]],
        )

        # 首轮采集计划行未被默默改写；第二轮另建计划行。
        first_plan_after = store.find("periodic", first_issue["plan_entry_id"])
        self.assertEqual(first_plan_after["传感器列表"], "S5")
        self.assertEqual(first_plan_after["登记编号"], first_issue["issue_no"])
        self.assertEqual(first_plan_after["生效版本"], "R1")
        second_plan = store.find("periodic", second_issue["plan_entry_id"])
        self.assertEqual(second_plan["传感器列表"], "S4、S5")
        self.assertEqual(second_plan["登记编号"], second_issue["issue_no"])
        self.assertEqual(second_plan["生效版本"], "R2")
        self.assertNotEqual(first_plan["id"], second_plan["id"])

        sheet = get_sheet(B2_SHEET)
        self.assertEqual([i["round"] for i in sheet["issues"]], [1, 2])

    # -- 采样频率逐台校验：缺频率设备不进首轮计划 ---------------------------

    def test_missing_frequency_device_never_enters_first_plan(self):
        resp = submit_acceptance({
            "sheet_no": "IA-B3-001",
            "segment": "B3",
            "constructor": "赵工",
            "devices": [
                {"sensor_no": "S6", "measure_type": "位移", "frequency": ""},
                {"sensor_no": "S7", "measure_type": "振动", "frequency": "20Hz"},
            ],
        })
        self.assertEqual(resp["summary"]["frequency_missing"], 1)
        # 安装关系仍可登记，但发行时逐条拦截。
        self.assertEqual(
            {i["sensor_no"]: i["outcome"] for i in resp["items"]},
            {"S6": "registered", "S7": "registered"},
        )

        issue = issue_for_sheet("IA-B3-001")
        self.assertEqual(issue["included_sensors"], ["S7"])
        decisions = {i["sensor_no"]: i for i in issue["items"]}
        self.assertEqual(decisions["S6"]["decision"], "excluded_frequency")
        self.assertIn("采样频率", decisions["S6"]["reason"])
        self.assertTrue(decisions["S7"]["included"])
        plan = store.find("periodic", issue["plan_entry_id"])
        self.assertEqual(plan["传感器列表"], "S7")

    # -- 中文键契约与通用模块适配器 ----------------------------------------

    def test_chinese_keys_and_generic_service_adapter(self):
        resp = submit_acceptance({
            "验收单号": "IA-CN-001",
            "安装桥段": "B9",
            "施工员": "钱工",
            "设备列表": [
                {"传感器编号": "S9", "测量类型": "位移", "采样频率": "30Hz"},
            ],
        })
        self.assertEqual(resp["sheet_no"], "IA-CN-001")
        self.assertEqual(resp["segment"], "B9")
        self.assertEqual(resp["items"][0]["sensor_no"], "S9")
        self.assertEqual(resp["items"][0]["frequency"], "30Hz")

        from app.services import service_for

        adapter = service_for("install_sheet")
        self.assertIsNotNone(adapter)
        entry, missing = adapter.create_entry({
            "验收单号": "IA-ADP-001", "安装桥段": "B4", "施工员": "孙工",
            "设备列表": [{"传感器编号": "S10", "测量类型": "振动", "采样频率": "10Hz"}],
        })
        self.assertEqual(missing, [])
        self.assertEqual(entry["sheet_no"], "IA-ADP-001")
        fetched = adapter.get_entry(entry["id"])
        self.assertEqual(fetched["sheet_no"], "IA-ADP-001")
        issued, message = adapter.run_action(entry["id"], "首轮发行")
        self.assertIsNotNone(issued)
        self.assertIn("ISSUE-", message)
        self.assertEqual(issued["included_sensors"], ["S10"])

    # -- 校验与 404 语义 ---------------------------------------------------

    def test_validation_errors(self):
        with self.assertRaises(BatchError):
            submit_acceptance({"sheet_no": "", "segment": "B2", "devices": []})
        with self.assertRaises(BatchError):
            submit_acceptance({"sheet_no": "IA-X", "segment": "B2"})
        with self.assertRaises(BatchError):
            submit_acceptance({"sheet_no": "IA-X", "segment": "B2",
                               "devices": [{"frequency": "10Hz"}]})
        with self.assertRaises(BatchError):
            submit_acceptance({"sheet_no": "IA-X", "segment": "B2", "devices": [
                {"sensor_no": "S1", "frequency": "10Hz"},
                {"sensor_no": "S1", "frequency": "20Hz"},
            ]})
        with self.assertRaises(BatchError):
            submit_acceptance({"sheet_no": "IA-NEW", "devices": [
                {"sensor_no": "S1", "frequency": "10Hz"}]})
        submit_acceptance(b2_payload(sheet="IA-SEG-1"))
        with self.assertRaises(BatchError):
            submit_acceptance({"sheet_no": "IA-SEG-1", "segment": "B99",
                               "devices": [{"sensor_no": "S5", "frequency": "50Hz"}]})

        with self.assertRaises(NotFoundError):
            get_sheet("IA-DOES-NOT-EXIST")
        with self.assertRaises(NotFoundError):
            get_issue("ISSUE-NOPE")
        with self.assertRaises(NotFoundError):
            release_relation(999999)

    # -- HTTP 路由已挂载 ---------------------------------------------------

    def test_http_routes_registered(self):
        from app.main import app

        # 新版 FastAPI 对 include_router 做惰性包装，OpenAPI 生成时才展开全部路径。
        paths = set(app.openapi()["paths"].keys())
        for expected in (
            "/api/install/sheets",
            "/api/install/sheets/{sheet_no}",
            "/api/install/sheets/{sheet_no}/resubmit",
            "/api/install/sheets/{sheet_no}/issue",
            "/api/install/issues",
            "/api/install/issues/{issue_no}",
            "/api/install/relations/{relation_id}/release",
            "/api/acceptance/sheets",
            "/api/install_acceptance/issues",
            "/api/install-batch/overview",
        ):
            self.assertIn(expected, paths, f"缺少路由 {expected}")


if __name__ == "__main__":
    unittest.main()

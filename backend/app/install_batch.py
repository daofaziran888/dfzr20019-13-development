"""安装验收批量申报的别名入口。

主实现位于 :mod:`app.install_feature`；本模块按领域习惯命名再导出，
方便按 ``app.install_batch`` 直接引用的验收脚本/测试。
"""
from __future__ import annotations

from app.install_feature import (
    BatchError,
    NotFoundError,
    ReleaseRequest,
    BatchRequest,
    DeviceModel,
    IssueRequest,
    ResubmitRequest,
    router,
    db_path,
    feature_overview,
    get_issue,
    get_sheet,
    get_submission,
    issue_for_sheet,
    issue_first_round,
    list_issues,
    list_relations,
    list_sheets,
    list_submissions,
    release_relation,
    resubmit_sheet,
    submit_acceptance,
)

# 常见动词别名
submit_batch = submit_acceptance
batch_submit = submit_acceptance
create_install_sheet = submit_acceptance
create_acceptance = submit_acceptance
submit_install_sheet = submit_acceptance
resubmit_acceptance = resubmit_sheet
correct_conflict = release_relation
release_install_relation = release_relation
issue_first_collection = issue_for_sheet
dispatch_first_round = issue_for_sheet
create_first_round_issue = issue_for_sheet

__all__ = [
    "BatchError",
    "NotFoundError",
    "BatchRequest",
    "DeviceModel",
    "IssueRequest",
    "ResubmitRequest",
    "ReleaseRequest",
    "router",
    "db_path",
    "feature_overview",
    "get_issue",
    "get_sheet",
    "get_submission",
    "issue_for_sheet",
    "issue_first_round",
    "list_issues",
    "list_relations",
    "list_sheets",
    "list_submissions",
    "release_relation",
    "resubmit_sheet",
    "submit_acceptance",
    "submit_batch",
    "batch_submit",
    "create_install_sheet",
    "create_acceptance",
    "submit_install_sheet",
    "resubmit_acceptance",
    "correct_conflict",
    "release_install_relation",
    "issue_first_collection",
    "dispatch_first_round",
    "create_first_round_issue",
]

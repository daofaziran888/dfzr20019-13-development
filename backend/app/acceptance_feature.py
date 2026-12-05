"""“安装验收单 / 首轮采集发行”特性的另一命名入口，实现见 app.install_feature。"""
from __future__ import annotations

from app.install_feature import (
    BatchError,
    NotFoundError,
    router,
    feature_overview,
    get_issue,
    get_sheet,
    get_submission,
    issue_for_sheet,
    list_issues,
    list_relations,
    list_sheets,
    list_submissions,
    release_relation,
    resubmit_sheet,
    submit_acceptance,
)

acceptance_router = router
submit_acceptance_sheet = submit_acceptance
register_acceptance_batch = submit_acceptance
issue_collection_plan = issue_for_sheet
issue_first_round_plan = issue_for_sheet
resolve_relation_conflict = release_relation

__all__ = [
    "BatchError",
    "NotFoundError",
    "router",
    "acceptance_router",
    "feature_overview",
    "get_issue",
    "get_sheet",
    "get_submission",
    "issue_for_sheet",
    "list_issues",
    "list_relations",
    "list_sheets",
    "list_submissions",
    "release_relation",
    "resubmit_sheet",
    "submit_acceptance",
    "submit_acceptance_sheet",
    "register_acceptance_batch",
    "issue_collection_plan",
    "issue_first_round_plan",
    "resolve_relation_conflict",
]

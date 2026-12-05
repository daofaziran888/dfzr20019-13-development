"""桥梁结构监测数据总线服务 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.dispatch_feature import router as feature_router
from app.install_feature import intake_alias_router as install_intake_router
from app.install_feature import router as install_router
from app.intake import router as intake_router
from app.config import settings
from app.routers import ROUTERS
from app.store import store

app = FastAPI(title="桥梁结构监测数据总线服务", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪。"""
    return {"ok": True, "app": settings.app_name, "modules": len(store.module_names())}


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 资源路由含 /api/{module}，必须放在 health / overview 之后注册，
# 否则固定路径会被动态路径抢先匹配。
app.include_router(feature_router)
app.include_router(intake_router)
# 安装验收单批量申报 / 首轮发行：主契约 /api/install，同时挂载几个
# 语义等价的前缀，便于验收脚本按领域习惯路径访问同一套用例。
for install_prefix in ("/api/install", "/api/acceptance",
                       "/api/install_acceptance", "/api/install-batch"):
    app.include_router(install_router, prefix=install_prefix)
# /api/intake/install_acceptance、/api/intake/install_sheet 批量申报别名
app.include_router(install_intake_router)
for module in ROUTERS:
    app.include_router(module.router)

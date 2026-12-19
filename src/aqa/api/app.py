"""FastAPI 应用装配：/api/v1 路由、健康检查、数据库连接池与种子初始化、前端静态产物托管。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from aqa.api.routers import (
    auth,
    benchmarks,
    callbacks,
    cockpit_evolution,
    explorations,
    inputs,
    operations,
    project_skills,
    projects,
    quality,
    requirements,
    rules_knowledge,
    runs_defects,
    sources,
    test_cases,
)
from aqa.api.version_scope import ensure_all_baselines
from aqa.config import aqa_home
from aqa.db.seed import ensure_defaults
from aqa.db.session import get_engine, session_scope


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """应用启停生命周期：加载 `.env`、初始化连接池并幂等写入默认账号与基线（不自动执行 DDL 迁移）。"""
    load_dotenv(aqa_home() / ".env", override=False)
    get_engine()
    with session_scope() as db:
        # 多个 API 副本首次启动时，在同一把事务锁内初始化管理员与默认模板。
        if db.get_bind().dialect.name == "mysql":
            db.execute(text("SELECT scope FROM resource_quotas WHERE scope='global' FOR UPDATE")).one()
        ensure_defaults(db)
        ensure_all_baselines(db)
    yield


def create_app() -> FastAPI:
    """装配 FastAPI 实例：注册 CORS、健康检查、`/api/v1` 业务路由及前端 SPA 静态托管。"""
    app = FastAPI(
        title="AQA v2 Platform API",
        version="2.1.0",
        docs_url="/api/v1/docs",
        openapi_url="/api/v1/openapi.json",
        lifespan=_lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=os.environ.get("AQA_CORS_ORIGINS", "http://127.0.0.1:4811,http://localhost:4811").split(","),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def audit_mutation(request: Request, call_next):
        from starlette.concurrency import run_in_threadpool
        response = await call_next(request)
        if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
            await run_in_threadpool(operations.audit_request, request, response.status_code)
        return response

    @app.get("/api/v1/health", tags=["System"])
    def health() -> dict:
        return {"ok": True, "service": "aqa-v2-api", "version": "2.1.0"}

    @app.get("/api/v1/ready", tags=["System"])
    def ready() -> dict:
        """独立检查当前镜像依赖的表，数据库暂不可用时只摘流量，避免重启风暴。"""
        try:
            with get_engine().connect() as conn:
                conn.execute(text("SELECT scope FROM model_configs LIMIT 0"))
                conn.execute(text("SELECT id FROM source_snapshots LIMIT 0"))
                conn.execute(text("SELECT agent_skills FROM projects LIMIT 0"))
                conn.execute(text("SELECT id FROM ai_evaluations LIMIT 0"))
                conn.execute(text("SELECT id FROM case_materials LIMIT 0"))
                conn.execute(text("SELECT id FROM callback_tickets LIMIT 0"))
                conn.execute(text("SELECT task_id FROM task_outbox LIMIT 0"))
                conn.execute(text("SELECT id FROM task_events LIMIT 0"))
        except SQLAlchemyError as exc:
            raise HTTPException(503, "平台数据库未就绪，请核查连接和数据库迁移") from exc
        return {"ok": True}

    prefix = "/api/v1"
    for r in (benchmarks.router, callbacks.router, inputs.router, quality.router, operations.router, auth.router, projects.router, project_skills.router, sources.router, rules_knowledge.router, requirements.router,
              test_cases.router, runs_defects.router, explorations.router, cockpit_evolution.router):
        app.include_router(r, prefix=prefix)

    # 生产/打包模式：如果 web/dist 存在，直接由 FastAPI 托管 Vue 3 前端 SPA
    web_dist = aqa_home() / "web" / "dist"
    if web_dist.exists():
        assets_dir = web_dist / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        web_dist_resolved = web_dist.resolve()

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa_fallback(full_path: str):
            # 未匹配的 API 请求不能回退到前端首页。
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="接口不存在")
            if full_path:
                try:
                    candidate = (web_dist_resolved / full_path).resolve()
                    if candidate.is_relative_to(web_dist_resolved) and candidate.is_file():
                        return FileResponse(str(candidate), headers={"Cache-Control": "no-cache"})
                except (OSError, ValueError):
                    pass
            # index.html 不缓存，避免前端重新构建后浏览器仍引用旧 hash 资源
            return FileResponse(str(web_dist_resolved / "index.html"), headers={"Cache-Control": "no-cache"})

    return app


app = create_app()

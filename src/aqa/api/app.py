"""FastAPI 应用装配：/api/v1 路由、健康检查、数据库连接池初始化。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redis.exceptions import RedisClusterException, RedisError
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
from aqa.config import aqa_home
from aqa.coordination.dedup import TaskConflict
from aqa.coordination.redis_client import cache, redis_environment
from aqa.db.session import get_engine
from aqa.provider_proxy import proxy, records, upstream


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """只加载配置和初始化连接池，建表与基础数据由部署阶段管理。"""
    load_dotenv(aqa_home() / ".env", override=False)
    redis_environment()
    get_engine()
    _app.state.proxy_settings = upstream.Settings()
    async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
        _app.state.proxy_transport = transport
        yield


def create_app() -> FastAPI:
    """装配 FastAPI 实例：注册 CORS、健康检查、`/api/v1` 业务路由。"""
    app = FastAPI(
        title="AQA Platform API",
        version="1.0.0",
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

    @app.exception_handler(TaskConflict)
    async def task_conflict(request: Request, exc: TaskConflict):
        return JSONResponse(status_code=409, content={
            "detail": {"message": str(exc), "task_id": exc.task_id, "status": exc.status},
        })

    @app.exception_handler(RedisError)
    @app.exception_handler(RedisClusterException)
    async def redis_unavailable(request: Request, exc: Exception):
        return JSONResponse(status_code=503, content={"detail": "Redis 未就绪，请检查连接和权限"})

    @app.middleware("http")
    async def audit_mutation(request: Request, call_next):
        from starlette.concurrency import run_in_threadpool
        # 先执行路由，审计才能读取鉴权和项目检查写入的请求上下文，以及最终响应状态码。
        response = await call_next(request)
        # 模型请求有独立的 model_requests 记录，无需写入管理操作审计表。
        if request.scope.get("endpoint") is proxy.proxy:
            return response
        if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
            await run_in_threadpool(operations.audit_request, request, response.status_code)
        return response

    @app.get("/api/v1/health", tags=["System"])
    def health() -> dict:
        return {"ok": True, "service": "aqa-api", "version": app.version}

    @app.get("/api/v1/ready", tags=["System"])
    def ready() -> dict:
        """检查 MySQL 表和 Redis。依赖短暂不可用时停止接收流量。"""
        try:
            with get_engine().connect() as conn:
                # LIMIT 0 仍会校验表和列是否存在，无需业务数据就能发现尚未应用的迁移。
                conn.execute(text("SELECT scope FROM model_configs LIMIT 0"))
                records.check_store(conn)
                conn.execute(text("SELECT id FROM source_snapshots LIMIT 0"))
                conn.execute(text("SELECT agent_skills FROM projects LIMIT 0"))
                conn.execute(text("SELECT id FROM ai_evaluations LIMIT 0"))
                conn.execute(text("SELECT id FROM case_materials LIMIT 0"))
                conn.execute(text("SELECT id FROM callback_tickets LIMIT 0"))
                conn.execute(text("SELECT task_id FROM task_outbox LIMIT 0"))
                conn.execute(text("SELECT id FROM task_events LIMIT 0"))
        except SQLAlchemyError as exc:
            raise HTTPException(503, "平台数据库未就绪，请核查连接和数据库迁移") from exc
        cache().ping()
        return {"ok": True}

    app.include_router(proxy.router)
    prefix = "/api/v1"
    for r in (benchmarks.router, callbacks.router, inputs.router, quality.router, operations.router, auth.router, projects.router, project_skills.router, sources.router, rules_knowledge.router, requirements.router,
              test_cases.router, runs_defects.router, explorations.router, cockpit_evolution.router):
        app.include_router(r, prefix=prefix)

    return app


app = create_app()

"""FastAPI 应用装配：/api/v1 路由、健康检查、生命周期建表与种子初始化、前端静态产物托管。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from aqa.api.routers import (
    auth,
    cockpit_evolution,
    explorations,
    projects,
    requirements,
    rules_knowledge,
    runs_defects,
    test_cases,
)
from aqa.config import aqa_home
from aqa.db.seed import ensure_defaults, seed_demo_projects
from aqa.db.session import init_db, session_scope


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    init_db()
    with session_scope() as db:
        ensure_defaults(db)
        if os.environ.get("AQA_SEED_DEMO", "1") == "1":
            seed_demo_projects(db)
    yield


def create_app() -> FastAPI:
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

    @app.get("/api/v1/health", tags=["System"])
    def health() -> dict:
        return {"ok": True, "service": "aqa-v2-api", "version": "2.1.0"}

    prefix = "/api/v1"
    for r in (auth.router, projects.router, rules_knowledge.router, requirements.router,
              test_cases.router, runs_defects.router, explorations.router, cockpit_evolution.router):
        app.include_router(r, prefix=prefix)

    # 生产/打包模式：如果 web/dist 存在，直接由 FastAPI 托管 Vue 3 前端 SPA
    web_dist = aqa_home() / "web" / "dist"
    if web_dist.exists():
        assets_dir = web_dist / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa_fallback(full_path: str):
            candidate = web_dist / full_path
            if full_path and candidate.is_file():
                return FileResponse(str(candidate))
            return FileResponse(str(web_dist / "index.html"))

    return app


app = create_app()

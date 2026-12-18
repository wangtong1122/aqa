# AQA v2 加固测试沙箱镜像（Python 3.12 + Claude Agent SDK + Playwright Chromium）
#
# 安全基线（参考 data-agent/deploy/coding-runtime/Dockerfile）：
# - 非 root 固定 UID/GID 10000:10000
# - 兼容 readOnlyRootFilesystem: true、capabilities.drop: [ALL]
# - 不保留 curl / wget，关闭遥测与自动升级
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers \
    AQA_HOME=/opt/aqa \
    AQA_CONFIG_DIR=/opt/aqa/config \
    AQA_WORKSPACE=/opt/aqa/workspace \
    AQA_STORAGE_DIR=/opt/aqa/storage \
    AQA_SANDBOX=1 \
    HOME=/tmp/aqa-home \
    XDG_CACHE_HOME=/tmp/xdg-cache \
    XDG_CONFIG_HOME=/tmp/xdg-config \
    TMPDIR=/tmp \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1 \
    DISABLE_BUG_COMMAND=1 \
    DO_NOT_TRACK=1

# 1. 基础工具（git、ripgrep 供 Agent 检索只读代码库，libatomic1 供 Playwright 驱动使用，中文字体防浏览器截图乱码）
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        fonts-wqy-zenhei \
        git \
        libatomic1 \
        ripgrep \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/aqa

# 2. 安装 Python 依赖（包含 claude-agent-sdk 及其内置 Claude Code CLI）
# 只根据依赖声明和锁文件安装第三方包，业务代码改动可复用这一层。
COPY pyproject.toml uv.lock ./
ENV PATH="/opt/aqa/.venv/bin:$PATH"
RUN pip install --no-cache-dir uv==0.9.4 \
    && uv sync --frozen --no-dev --no-editable --no-install-project \
    && playwright install --with-deps chromium \
    && chmod -R a+rX /opt/playwright-browsers \
    && apt-get purge -y --auto-remove curl wget \
    && rm -rf /var/lib/apt/lists/* /root/.cache

COPY README.md alembic.ini ./
COPY migrations ./migrations
COPY src ./src
COPY skills ./skills
RUN uv sync --frozen --no-dev --no-editable --no-cache

# 3. 创建非 root 用户 10000:10000
RUN groupadd -g 10000 runtime \
    && useradd -u 10000 -g 10000 -M -d /tmp/aqa-home -s /bin/bash runtime \
    && mkdir -p /opt/aqa/config /opt/aqa/workspace /opt/aqa/storage \
    && chown 10000:10000 /opt/aqa/config /opt/aqa/workspace /opt/aqa/storage

USER 10000:10000
WORKDIR /opt/aqa/workspace

ENTRYPOINT ["aqa"]
CMD ["--help"]

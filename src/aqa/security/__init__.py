"""安全测试与越权检测能力（只读跨账号差分重放等）。"""

from __future__ import annotations

from aqa.security.diff_replay import run_cross_actor_replay

__all__ = ["run_cross_actor_replay"]

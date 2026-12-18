"""全仓无截断代码语义契约图谱采集器（Backend APIs / Frontend Routes / OpenAPI）。

特性：
- 彻底取消 200 文件限制，遍历全仓源码（自动忽略构建产物与依赖目录）；
- 按 `<repo_name>_<head_sha>` 缓存在 `workspace/context_cache/<project_id>/code_map/`，同一 Commit 秒级命中；
- 提取 FastAPI / Flask / Django、Spring Boot、Go Gin/Echo 后端接口、鉴权注解与 DTO 字段提示；
- 提取 Vue Router / React Router 前端路由、页面 meta 权限、`v-hasPermi` / `v-permission` 按钮指令与 API 调用；
- 对 `allowed_hosts` 白名单内的被测环境可选只读探测 OpenAPI/Swagger 实时契约。
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from aqa.config import workspace_root
from aqa.context.git_collector import inspect_repo_git

logger = logging.getLogger(__name__)

IGNORE_DIRS = {
    "node_modules",
    ".git",
    "dist",
    "target",
    ".venv",
    "venv",
    "__pycache__",
    "build",
    ".next",
    ".nuxt",
    ".idea",
    ".vscode",
    ".gradle",
    ".mvn",
    "coverage",
    "vendor",
    ".cache",
    "out",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}

CODE_EXTENSIONS = {".py", ".java", ".kt", ".go", ".ts", ".tsx", ".js", ".jsx", ".vue"}

OPENAPI_ENDPOINTS = ("/openapi.json", "/v3/api-docs", "/swagger.json")


def _safe_slug(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.\-]+", "_", (name or "").strip()).strip("_")
    return cleaned or "repo"


def _join_url_path(prefix: str, sub: str) -> str:
    p = (prefix or "").strip()
    s = (sub or "").strip()
    if not p and not s:
        return "/"
    if not p:
        return s if s.startswith("/") else "/" + s
    if not s or s == "/":
        return p if p.startswith("/") else "/" + p
    joined = f"{p.rstrip('/')}/{s.lstrip('/')}"
    return joined if joined.startswith("/") else "/" + joined


def _read_text_safe(path: Path, max_bytes: int = 2 * 1024 * 1024) -> str:
    try:
        if path.stat().st_size > max_bytes:
            return ""
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _repo_entry_norm(repo: Any) -> dict[str, Any]:
    if isinstance(repo, dict):
        lp = str(repo.get("local_path") or repo.get("path") or "").strip()
        name = str(repo.get("name") or (Path(lp).name if lp else "repo")).strip()
        return {
            "name": name,
            "local_path": lp,
            "repo_type": str(repo.get("repo_type") or ""),
            "surface_code": str(repo.get("surface_code") or ""),
        }
    lp = str(getattr(repo, "path", "") or getattr(repo, "local_path", "") or "").strip()
    name = str(getattr(repo, "name", "") or (Path(lp).name if lp else "repo")).strip()
    return {
        "name": name,
        "local_path": lp,
        "repo_type": str(getattr(repo, "repo_type", "") or ""),
        "surface_code": str(getattr(repo, "surface_code", "") or ""),
    }


def _walk_repo_files(repo_path: Path) -> list[Path]:
    files: list[Path] = []
    for root, dirs, fnames in os.walk(repo_path):
        dirs[:] = [d for d in sorted(dirs) if d not in IGNORE_DIRS]
        for fn in sorted(fnames):
            p = Path(root) / fn
            if p.suffix.lower() in CODE_EXTENSIONS:
                files.append(p)
    return files


def _nogit_fingerprint(files: list[Path], repo_path: Path) -> str:
    h = hashlib.sha256()
    for p in files:
        try:
            st = p.stat()
            rel = str(p.relative_to(repo_path))
            h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8", errors="ignore"))
        except OSError:
            continue
    return "nogit_" + h.hexdigest()[:12]


# ---------------------------------------------------------------- Python (FastAPI / Flask / Django)


def _ast_str_val(node: ast.AST | None, consts: dict[str, str] | None = None) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and consts and node.id in consts:
        return consts[node.id]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _ast_str_val(node.left, consts)
        right = _ast_str_val(node.right, consts)
        if left or right:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            elif isinstance(v, ast.FormattedValue):
                parts.append("{" + ast.unparse(v.value) + "}")
        return "".join(parts)
    return ""


def _extract_depends_from_expr(node: ast.AST) -> list[str]:
    out: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn_name = ""
            if isinstance(sub.func, ast.Name):
                fn_name = sub.func.id
            elif isinstance(sub.func, ast.Attribute):
                fn_name = sub.func.attr
            if fn_name in ("Depends", "Security"):
                try:
                    out.append(ast.unparse(sub))
                except Exception:  # noqa: BLE001
                    out.append(fn_name)
    return out


def _collect_python_dtos(py_files: list[Path]) -> dict[str, list[str]]:
    dtos: dict[str, list[str]] = {}
    for path in py_files:
        src = _read_text_safe(path)
        if not src or ("BaseModel" not in src and "TypedDict" not in src and "dataclass" not in src):
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [ast.unparse(b) for b in node.bases]
            dec_names = [ast.unparse(d) for d in node.decorator_list]
            is_dto = any(
                k in b for b in bases for k in ("BaseModel", "TypedDict", "Schema")
            ) or any("dataclass" in d for d in dec_names)
            if not is_dto:
                continue
            fields: list[str] = []
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    fname = stmt.target.id
                    if fname.startswith("_"):
                        continue
                    ftype = ast.unparse(stmt.annotation) if stmt.annotation else "Any"
                    fields.append(f"{fname}: {ftype}")
            if fields:
                dtos[node.name] = fields[:40]
    return dtos


_PY_ROUTE_METHODS = {"get", "post", "put", "delete", "patch", "head", "options", "api_route", "route"}
_PY_IGNORE_PARAM_TYPES = {
    "Session",
    "AsyncSession",
    "Request",
    "Response",
    "BackgroundTasks",
    "WebSocket",
    "HTTPAuthorizationCredentials",
}


def _extract_python_file(
    path: Path, repo_name: str, repo_path: Path, dto_map: dict[str, list[str]]
) -> tuple[list[dict[str, Any]], set[str]]:
    src = _read_text_safe(path)
    if not src:
        return [], set()
    rel = str(path.relative_to(repo_path))
    stacks: set[str] = set()
    endpoints: list[dict[str, Any]] = []

    try:
        tree = ast.parse(src)
    except SyntaxError:
        return endpoints, stacks

    # 模块级字符串常量和 Router / Blueprint 前缀
    consts: dict[str, str] = {}
    router_prefixes: dict[str, str] = {}
    router_deps: dict[str, list[str]] = {}

    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            var = node.targets[0].id
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                consts[var] = node.value.value
            elif isinstance(node.value, ast.Call):
                call_name = ""
                if isinstance(node.value.func, ast.Name):
                    call_name = node.value.func.id
                elif isinstance(node.value.func, ast.Attribute):
                    call_name = node.value.func.attr
                if call_name in ("APIRouter", "FastAPI"):
                    stacks.add("python/fastapi")
                    for kw in node.value.keywords:
                        if kw.arg == "prefix":
                            router_prefixes[var] = _ast_str_val(kw.value, consts)
                        elif kw.arg == "dependencies":
                            router_deps[var] = _extract_depends_from_expr(kw.value)
                elif call_name in ("Blueprint", "Flask"):
                    stacks.add("python/flask")
                    for kw in node.value.keywords:
                        if kw.arg == "url_prefix":
                            router_prefixes[var] = _ast_str_val(kw.value, consts)

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        extra_auth_decs: list[str] = []
        route_decs: list[tuple[str, str, list[str], str, int]] = []
        for dec in node.decorator_list:
            if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                attr = dec.func.attr.lower()
                owner = dec.func.value.id if isinstance(dec.func.value, ast.Name) else ""
                if attr in _PY_ROUTE_METHODS:
                    sub_path = _ast_str_val(dec.args[0], consts) if dec.args else ""
                    if not sub_path:
                        for kw in dec.keywords:
                            if kw.arg in ("path", "rule"):
                                sub_path = _ast_str_val(kw.value, consts)
                    if not sub_path and not owner:
                        continue
                    # 忽略像 dict.get(...) 这类非装饰器情形（已处于 decorator_list 中）
                    methods: list[str] = []
                    dec_auth: list[str] = list(router_deps.get(owner, []))
                    for kw in dec.keywords:
                        if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                            for el in kw.value.elts:
                                mv = _ast_str_val(el, consts)
                                if mv:
                                    methods.append(mv.upper())
                        elif kw.arg == "dependencies":
                            dec_auth.extend(_extract_depends_from_expr(kw.value))
                    if attr in ("route", "api_route"):
                        if not methods:
                            methods = ["GET"]
                    else:
                        methods = [attr.upper()]
                    prefix = router_prefixes.get(owner, "")
                    full_path = _join_url_path(prefix, sub_path)
                    fw = "flask" if attr == "route" and "python/fastapi" not in stacks else "fastapi"
                    stacks.add(f"python/{fw}")
                    for m in methods:
                        route_decs.append((m, full_path, dec_auth, fw, dec.lineno))
                    continue
            # 其他可能是鉴权装饰器
            dec_txt = ast.unparse(dec)
            if re.search(r"(auth|login|perm|role|guard|require)", dec_txt, re.IGNORECASE):
                extra_auth_decs.append(f"@{dec_txt}")

        if not route_decs:
            continue

        # 提取参数中的 Depends(...) 与 DTO 提示
        fn_auth: list[str] = list(extra_auth_decs)
        dto_hints: list[str] = []
        all_args = list(node.args.posonlyargs) + list(node.args.args)
        defaults = [None] * (len(all_args) - len(node.args.defaults)) + list(node.args.defaults)
        for arg, dflt in zip(all_args, defaults, strict=False):
            if arg.arg in ("self", "cls"):
                continue
            dep_hits = _extract_depends_from_expr(dflt) if dflt is not None else []
            if dep_hits:
                fn_auth.extend(dep_hits)
                continue
            ann_str = ast.unparse(arg.annotation) if arg.annotation else ""
            if ann_str in _PY_IGNORE_PARAM_TYPES:
                continue
            base_type = ann_str.split("[", 1)[0].split(".")[-1].strip()
            if base_type in dto_map:
                dto_hints.append(f"{base_type}({', '.join(dto_map[base_type][:20])})")
            elif (
                ann_str and dflt is not None and any(k in ast.unparse(dflt) for k in ("Body(", "Query(", "Form(", "File("))
            ) or (
                base_type and base_type[0:1].isupper() and base_type not in ("str", "int", "float", "bool", "Any", "Optional")
            ):
                dto_hints.append(f"{arg.arg}: {ann_str}")

        for arg, dflt in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=False):
            dep_hits = _extract_depends_from_expr(dflt) if dflt is not None else []
            if dep_hits:
                fn_auth.extend(dep_hits)

        for method, full_path, dec_auth, fw, lineno in route_decs:
            auth_merged = list(dict.fromkeys([*dec_auth, *fn_auth]))
            endpoints.append(
                {
                    "repo": repo_name,
                    "file": rel,
                    "line": lineno,
                    "method": method,
                    "path": full_path,
                    "handler": node.name,
                    "framework": fw,
                    "auth": auth_merged,
                    "dto_hints": list(dict.fromkeys(dto_hints)),
                }
            )

    # Django urls.py 兼容
    if "urlpatterns" in src:
        stacks.add("python/django")
        for m in re.finditer(r'\b(?:re_)?path\(\s*[rR]?["\']([^"\']+)["\']\s*,\s*([A-Za-z0-9_.]+)', src):
            lineno = src[: m.start()].count("\n") + 1
            endpoints.append(
                {
                    "repo": repo_name,
                    "file": rel,
                    "line": lineno,
                    "method": "ANY",
                    "path": _join_url_path("/", m.group(1)),
                    "handler": m.group(2),
                    "framework": "django",
                    "auth": [],
                    "dto_hints": [],
                }
            )

    return endpoints, stacks


# ---------------------------------------------------------------- Java / Kotlin (Spring Boot)

_SPRING_MAPPING_RE = re.compile(
    r"@(GetMapping|PostMapping|PutMapping|DeleteMapping|PatchMapping|RequestMapping)\s*(?:\(([^)]*)\))?",
    re.MULTILINE,
)
_SPRING_AUTH_RE = re.compile(
    r"@(?:PreAuthorize|PostAuthorize|Secured|RolesAllowed|RequiresPermissions|RequiresRoles|SaCheckPermission|SaCheckRole|RequirePermission)\s*\([^)]*\)"
)
_SPRING_METHOD_MAP = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "DeleteMapping": "DELETE",
    "PatchMapping": "PATCH",
}


def _extract_spring_paths(arg_str: str) -> list[str]:
    if not arg_str or not arg_str.strip():
        return [""]
    # 优先找 value = ... 或 path = ...
    vp = re.search(r"(?:value|path)\s*=\s*(\{[^}]*\}|\"[^\"]*\")", arg_str)
    if vp:
        paths = re.findall(r'"([^"]*)"', vp.group(1))
        return paths or [""]
    # 否则位置参数：排除 method = RequestMethod.XXX 等键值参数
    stripped = re.sub(r"\b\w+\s*=\s*(?:\{[^}]*\}|\"[^\"]*\"|[^,]+)", "", arg_str)
    paths = re.findall(r'"([^"]*)"', stripped)
    if paths:
        return paths
    # 兜底：若整个参数只有一个字符串字面量
    all_str = re.findall(r'"([^"]*)"', arg_str)
    return all_str[:1] if all_str and "method" not in arg_str else [""]


def _collect_java_dtos(java_files: list[Path]) -> dict[str, list[str]]:
    dtos: dict[str, list[str]] = {}
    class_re = re.compile(r"\b(?:class|record)\s+([A-Z][A-Za-z0-9_]*)\b")
    field_re = re.compile(
        r"((?:@(?:NotNull|NotBlank|NotEmpty|Size|Min|Max|DecimalMin|DecimalMax|Pattern|Email|Valid)\s*(?:\([^)]*\))?\s*)*)"
        r"private\s+([A-Za-z0-9_<>, ?\[\]]+?)\s+([a-zA-Z_][A-Za-z0-9_]*)\s*[;=]"
    )
    for path in java_files:
        src = _read_text_safe(path)
        if not src:
            continue
        cm = class_re.search(src)
        if not cm:
            continue
        cls_name = cm.group(1)
        looks_dto = bool(
            re.search(r"(DTO|Dto|Req|Request|VO|Vo|Form|Param|Query|Cmd|Body|Input|Entity)$", cls_name)
            or re.search(r"@(?:Data|Getter|Setter|NotNull|NotBlank|NotEmpty|Valid|Schema)", src)
        )
        if not looks_dto:
            continue
        fields: list[str] = []
        for fm in field_re.finditer(src):
            annos = " ".join(re.findall(r"@[A-Za-z0-9_]+(?:\([^)]*\))?", fm.group(1) or ""))
            ftype = " ".join(fm.group(2).split())
            fname = fm.group(3)
            fields.append(f"{fname}: {ftype}" + (f" [{annos}]" if annos else ""))
        if fields:
            dtos[cls_name] = fields[:40]
    return dtos


def _extract_spring_file(
    path: Path, repo_name: str, repo_path: Path, dto_map: dict[str, list[str]]
) -> tuple[list[dict[str, Any]], set[str]]:
    src = _read_text_safe(path)
    if not src:
        return [], set()
    if not re.search(r"@(?:RestController|Controller|RequestMapping|GetMapping|PostMapping|PutMapping|DeleteMapping|PatchMapping)\b", src):
        return [], set()

    rel = str(path.relative_to(repo_path))
    stacks = {"java/spring"}
    endpoints: list[dict[str, Any]] = []

    class_match = re.search(r"\b(?:public\s+)?class\s+([A-Za-z0-9_]+)", src)
    class_pos = class_match.start() if class_match else -1

    class_base_paths: list[str] = [""]
    class_auth: list[str] = []
    if class_pos > 0:
        header = src[:class_pos]
        class_auth = [m.group(0).strip() for m in _SPRING_AUTH_RE.finditer(header)]
        for cm in _SPRING_MAPPING_RE.finditer(header):
            if cm.group(1) == "RequestMapping":
                class_base_paths = _extract_spring_paths(cm.group(2) or "")

    body_offset = max(0, class_pos)
    body = src[body_offset:]

    for m in _SPRING_MAPPING_RE.finditer(body):
        ann_name = m.group(1)
        ann_args = m.group(2) or ""
        abs_start = body_offset + m.start()
        lineno = src[:abs_start].count("\n") + 1

        # 确定 HTTP 方法
        if ann_name in _SPRING_METHOD_MAP:
            methods = [_SPRING_METHOD_MAP[ann_name]]
        else:
            rm_hits = re.findall(r"RequestMethod\.(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)", ann_args)
            methods = rm_hits or ["ANY"]

        sub_paths = _extract_spring_paths(ann_args)

        # 查找同一方法块前后相邻的鉴权注解与方法签名
        lookback_start = max(body_offset, abs_start - 500)
        prev_chunk = src[lookback_start:abs_start]
        # 截断到上一个 '}' 或 ';' 之后，避免串到上一个方法
        cut = max(prev_chunk.rfind("}"), prev_chunk.rfind(";"))
        if cut >= 0:
            prev_chunk = prev_chunk[cut + 1 :]
        lookahead = src[body_offset + m.end() : min(len(src), body_offset + m.end() + 700)]
        sig_end = lookahead.find("{")
        if sig_end < 0:
            sig_end = lookahead.find(";")
        sig_chunk = lookahead[:sig_end] if sig_end >= 0 else lookahead[:300]

        method_auth = [am.group(0).strip() for am in _SPRING_AUTH_RE.finditer(prev_chunk + "\n" + sig_chunk)]
        auth_merged = list(dict.fromkeys([*class_auth, *method_auth]))

        # 提取方法名与参数 DTO
        hm = re.search(r"\b([a-zA-Z_][A-Za-z0-9_]*)\s*\(([^)]*)\)", sig_chunk, re.DOTALL)
        handler = hm.group(1) if hm else ""
        params_txt = hm.group(2) if hm else ""
        dto_hints: list[str] = []
        for pm in re.finditer(
            r"(?:@(?:Valid|Validated|RequestBody|RequestParam|PathVariable)\s*(?:\([^)]*\))?\s*)+"
            r"([A-Za-z0-9_<>, ?]+?)\s+([a-zA-Z_][A-Za-z0-9_]*)",
            params_txt,
        ):
            ptype = pm.group(1).strip().split("<", 1)[0].split(".")[-1]
            pname = pm.group(2).strip()
            if ptype in dto_map:
                dto_hints.append(f"{ptype}({', '.join(dto_map[ptype][:20])})")
            else:
                dto_hints.append(f"{pname}: {ptype}")

        for bp in class_base_paths:
            for sp in sub_paths:
                full_path = _join_url_path(bp, sp)
                for http_method in methods:
                    endpoints.append(
                        {
                            "repo": repo_name,
                            "file": rel,
                            "line": lineno,
                            "method": http_method,
                            "path": full_path,
                            "handler": handler,
                            "framework": "spring",
                            "auth": auth_merged,
                            "dto_hints": list(dict.fromkeys(dto_hints)),
                        }
                    )

    return endpoints, stacks


# ---------------------------------------------------------------- Go (Gin / Echo / net/http)

_GO_GROUP_RE = re.compile(
    r'([A-Za-z_][A-Za-z0-9_]*)\s*:?=\s*([A-Za-z_][A-Za-z0-9_.]*)\.Group\(\s*"([^"]*)"(?:\s*,\s*([^)]*))?\)'
)
_GO_ROUTE_RE = re.compile(
    r'\b([A-Za-z_][A-Za-z0-9_.]*)\.(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|Any|Get|Post|Put|Delete|Patch)\(\s*"([^"]*)"\s*,\s*([^)\n]+)\)'
)
_GO_HTTP_HANDLE_RE = re.compile(r'\bhttp\.HandleFunc\(\s*"([^"]+)"\s*,\s*([A-Za-z0-9_.]+)')


def _extract_go_file(path: Path, repo_name: str, repo_path: Path) -> tuple[list[dict[str, Any]], set[str]]:
    src = _read_text_safe(path)
    if not src:
        return [], set()
    rel = str(path.relative_to(repo_path))
    stacks: set[str] = set()
    endpoints: list[dict[str, Any]] = []

    if "gin-gonic/gin" in src:
        stacks.add("go/gin")
    if "labstack/echo" in src:
        stacks.add("go/echo")

    # 收集 Go 结构体 DTO
    go_structs: dict[str, list[str]] = {}
    for sm in re.finditer(r"type\s+([A-Z][A-Za-z0-9_]*)\s+struct\s*\{([^}]*)\}", src, re.DOTALL):
        sname = sm.group(1)
        sfields: list[str] = []
        for line in sm.group(2).splitlines():
            fm = re.match(r"\s*([A-Z][A-Za-z0-9_]*)\s+([^\s`]+)(?:\s*`([^`]*)`)?", line)
            if fm:
                tag = fm.group(3) or ""
                jtag = re.search(r'json:"([^",]+)', tag)
                btag = re.search(r'(?:binding|validate):"([^"]+)"', tag)
                fname = jtag.group(1) if jtag else fm.group(1)
                hint = f"{fname}: {fm.group(2)}" + (f" [{btag.group(1)}]" if btag else "")
                sfields.append(hint)
        if sfields:
            go_structs[sname] = sfields[:30]

    groups: dict[str, tuple[str, list[str]]] = {}
    for gm in _GO_GROUP_RE.finditer(src):
        var, parent, prefix, mws = gm.group(1), gm.group(2), gm.group(3), gm.group(4) or ""
        parent_prefix, parent_mws = groups.get(parent, ("", []))
        mw_list = [x.strip() for x in mws.split(",") if x.strip()]
        groups[var] = (_join_url_path(parent_prefix, prefix), [*parent_mws, *mw_list])

    fw = "echo" if "go/echo" in stacks else ("gin" if "go/gin" in stacks else "go")
    for rm in _GO_ROUTE_RE.finditer(src):
        owner, method, sub_path, args_raw = rm.group(1), rm.group(2).upper(), rm.group(3), rm.group(4)
        parent_prefix, parent_mws = groups.get(owner, ("", []))
        arg_parts = [a.strip() for a in args_raw.split(",") if a.strip()]
        handler = arg_parts[-1] if arg_parts else ""
        route_mws = arg_parts[:-1]
        auth_list = list(dict.fromkeys([*parent_mws, *route_mws]))
        lineno = src[: rm.start()].count("\n") + 1
        if fw == "go":
            stacks.add("go/gin")
        endpoints.append(
            {
                "repo": repo_name,
                "file": rel,
                "line": lineno,
                "method": "ANY" if method == "ANY" else method,
                "path": _join_url_path(parent_prefix, sub_path),
                "handler": handler,
                "framework": fw,
                "auth": auth_list,
                "dto_hints": [f"{k}({', '.join(v[:15])})" for k, v in list(go_structs.items())[:5]] if go_structs else [],
            }
        )

    for hm in _GO_HTTP_HANDLE_RE.finditer(src):
        lineno = src[: hm.start()].count("\n") + 1
        stacks.add("go/net-http")
        endpoints.append(
            {
                "repo": repo_name,
                "file": rel,
                "line": lineno,
                "method": "ANY",
                "path": _join_url_path("/", hm.group(1)),
                "handler": hm.group(2),
                "framework": "net/http",
                "auth": [],
                "dto_hints": [],
            }
        )

    return endpoints, stacks


# ---------------------------------------------------------------- Frontend (Vue / React)

_FE_BTN_PERM_PATTERNS = [
    re.compile(r"""v-has-?permi(?:ssion)?\s*=\s*(["'])(?P<val>.*?)\1""", re.IGNORECASE),
    re.compile(r"""v-permission\s*=\s*(["'])(?P<val>.*?)\1""", re.IGNORECASE),
    re.compile(r"""v-has-?role\s*=\s*(["'])(?P<val>.*?)\1""", re.IGNORECASE),
    re.compile(r"""v-auth\s*=\s*(["'])(?P<val>.*?)\1""", re.IGNORECASE),
    re.compile(r"""\b(?:hasPermi|hasPermission|checkPermi|checkPermission)\(\s*(?P<val>[^)]+)\)"""),
]

_FE_API_URL_PATTERNS = [
    re.compile(
        r"""\b(?:axios|request|http|api|client|fetch)\s*(?:\.\s*(?:get|post|put|delete|patch|request))?\s*(?:<[^>]*>)?\(\s*[`'"](/(?:api|v\d|auth|admin|sys|system|user|order|project)[A-Za-z0-9_./:${}\-]*)[`'"]""",
        re.IGNORECASE,
    ),
    re.compile(r"""\burl\s*:\s*[`'"](/[A-Za-z0-9_./:${}\-]{2,})[`'"]"""),
    re.compile(r"""[`'"](/api/[A-Za-z0-9_./:${}\-]+)[`'"]"""),
]


def _extract_fe_button_perms(src: str) -> list[str]:
    perms: list[str] = []
    for pat in _FE_BTN_PERM_PATTERNS:
        for m in pat.finditer(src):
            raw = m.group("val").strip()
            # 提取引号内的权限字符串（如 ['sys:user:add', 'sys:user:edit']）
            inner = re.findall(r"""['"]([^'"]+)['"]""", raw)
            if inner:
                perms.extend(inner)
            elif raw:
                perms.append(raw)
    return list(dict.fromkeys(perms))


def _extract_fe_api_urls(src: str) -> list[str]:
    urls: list[str] = []
    for pat in _FE_API_URL_PATTERNS:
        for m in pat.finditer(src):
            u = m.group(1).strip()
            if u and not u.startswith("//") and not re.search(r"\.(?:png|jpg|jpeg|svg|css|scss|less|ico|woff2?)$", u, re.IGNORECASE):
                urls.append(u)
    return list(dict.fromkeys(urls))


def _collect_fe_api_modules(fe_files: list[Path], repo_path: Path) -> dict[str, list[str]]:
    """建立前端 api 模块文件路径/导出函数名 -> 接口 URL 列表 的映射。"""
    api_map: dict[str, list[str]] = {}
    for p in fe_files:
        if p.suffix.lower() not in (".ts", ".js"):
            continue
        rel = str(p.relative_to(repo_path))
        low = rel.lower()
        if "/api/" not in f"/{low}" and "service" not in low and "request" not in low:
            continue
        src = _read_text_safe(p)
        if not src:
            continue
        urls = _extract_fe_api_urls(src)
        if urls:
            stem_key = rel.rsplit(".", 1)[0]
            api_map[rel] = urls
            api_map[stem_key] = urls
            api_map[p.stem] = urls
            for exp_m in re.finditer(r"export\s+(?:const|function|async\s+function)\s+([A-Za-z0-9_]+)", src):
                api_map[exp_m.group(1)] = urls
    return api_map


def _resolve_fe_component_path(raw_comp: str, repo_path: Path, all_fe_rels: list[str]) -> str:
    cleaned = raw_comp.strip().strip("'\"`")
    if not cleaned:
        return ""
    cleaned = re.sub(r"^@/", "src/", cleaned)
    cleaned = re.sub(r"^\.\.?/", "", cleaned)
    if (repo_path / cleaned).exists():
        return cleaned
    for ext in (".vue", ".tsx", ".jsx", ".ts", ".js"):
        if (repo_path / (cleaned + ext)).exists():
            return cleaned + ext
    # 按尾部匹配
    for rel in all_fe_rels:
        if rel.endswith(cleaned) or rel.rsplit(".", 1)[0].endswith(cleaned.rsplit(".", 1)[0]):
            return rel
    return cleaned


def _extract_balanced_block(text: str, start_brace: int) -> str:
    depth = 0
    in_str: str | None = None
    escaped = False
    for idx in range(start_brace, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start_brace : idx + 1]
    return text[start_brace : min(len(text), start_brace + 2000)]


def _extract_frontend_repo(
    fe_files: list[Path], repo_name: str, repo_path: Path
) -> tuple[list[dict[str, Any]], set[str]]:
    stacks: set[str] = set()
    routes: list[dict[str, Any]] = []
    all_fe_rels = [str(p.relative_to(repo_path)) for p in fe_files]
    api_mod_map = _collect_fe_api_modules(fe_files, repo_path)

    # 先扫描每个视图组件的按钮权限与接口调用
    comp_info: dict[str, dict[str, list[str]]] = {}
    for p in fe_files:
        if p.suffix.lower() == ".vue":
            stacks.add("frontend/vue")
        elif p.suffix.lower() in (".tsx", ".jsx"):
            stacks.add("frontend/react")
        if p.suffix.lower() not in (".vue", ".tsx", ".jsx"):
            continue
        rel = str(p.relative_to(repo_path))
        src = _read_text_safe(p)
        if not src:
            continue
        btn_perms = _extract_fe_button_perms(src)
        api_calls = _extract_fe_api_urls(src)
        # 解析 import 进来的 api 模块或函数
        for im in re.finditer(r"""import\s+(?:\{([^}]+)\}|([A-Za-z0-9_]+))\s+from\s+['"]([^'"]+)['"]""", src):
            imported_names = [x.strip().split(" as ")[0].strip() for x in (im.group(1) or "").split(",") if x.strip()]
            if im.group(2):
                imported_names.append(im.group(2).strip())
            mod_path = re.sub(r"^@/", "src/", im.group(3).strip())
            for k in (mod_path, mod_path.rsplit("/", 1)[-1], *imported_names):
                if k in api_mod_map:
                    api_calls.extend(api_mod_map[k])
        comp_info[rel] = {
            "button_permissions": list(dict.fromkeys(btn_perms)),
            "api_calls": list(dict.fromkeys(api_calls)),
        }

    referenced_comps: set[str] = set()

    # 解析路由文件（Vue Router & React Router）
    for p in fe_files:
        src = _read_text_safe(p)
        if not src:
            continue
        rel = str(p.relative_to(repo_path))
        low = rel.lower()

        # 收集本文件静态 import 映射：Symbol -> path
        static_imports: dict[str, str] = {}
        for im in re.finditer(r"""import\s+([A-Za-z0-9_]+)\s+from\s+['"]([^'"]+)['"]""", src):
            static_imports[im.group(1)] = im.group(2)

        is_vue_router = (
            "vue-router" in src
            or "createRouter" in src
            or "new VueRouter" in src
            or ("router" in low and "path:" in src)
        )
        if is_vue_router:
            stacks.add("frontend/vue")
            for pm in re.finditer(r"""\{[^{}]*?\bpath\s*:\s*['"]([^'"]+)['"]""", src):
                brace_pos = pm.start()
                block = _extract_balanced_block(src, brace_pos)
                # 仅提取本路由自身的顶部属性（排除 children 内部）
                head_part = re.split(r"\bchildren\s*:", block, maxsplit=1)[0]
                r_path = pm.group(1).strip()
                nm = re.search(r"""\bname\s*:\s*['"]([^'"]+)['"]""", head_part)
                r_name = nm.group(1) if nm else ""
                comp_raw = ""
                lazy_m = re.search(r"""component\s*:\s*\(\)\s*=>\s*import\(\s*['"]([^'"]+)['"]\s*\)""", head_part)
                if lazy_m:
                    comp_raw = lazy_m.group(1)
                else:
                    direct_m = re.search(r"""\bcomponent\s*:\s*([A-Za-z0-9_]+)""", head_part)
                    if direct_m:
                        sym = direct_m.group(1)
                        comp_raw = static_imports.get(sym, sym)
                comp_resolved = _resolve_fe_component_path(comp_raw, repo_path, all_fe_rels)
                if comp_resolved:
                    referenced_comps.add(comp_resolved)

                meta_perms: list[str] = []
                meta_m = re.search(r"\bmeta\s*:\s*\{", head_part)
                if meta_m:
                    meta_blk = _extract_balanced_block(head_part, meta_m.end() - 1)
                    for perm_m in re.finditer(
                        r"""\b(?:permissions?|roles?|auth|requiresAuth)\s*:\s*(\[[^\]]*\]|['"][^'"]+['"]|true|false)""",
                        meta_blk,
                        re.IGNORECASE,
                    ):
                        val = perm_m.group(1).strip()
                        strs = re.findall(r"""['"]([^'"]+)['"]""", val)
                        if strs:
                            meta_perms.extend(strs)
                        elif val.lower() == "true":
                            meta_perms.append("requiresAuth")

                ci = comp_info.get(comp_resolved, {})
                lineno = src[:brace_pos].count("\n") + 1
                routes.append(
                    {
                        "repo": repo_name,
                        "file": rel,
                        "line": lineno,
                        "path": r_path,
                        "name": r_name,
                        "component": comp_resolved or comp_raw,
                        "meta_permissions": list(dict.fromkeys(meta_perms)),
                        "button_permissions": list(ci.get("button_permissions", [])),
                        "api_calls": list(ci.get("api_calls", [])),
                    }
                )

        # Angular Router (Routes = [{ path: '...', component: ..., canActivate: [...] }])
        is_angular_router = (
            "@angular/router" in src
            or ("routing" in low and "Routes" in src and "path:" in src)
        )
        if is_angular_router and not is_vue_router:
            stacks.add("frontend/angular")
            for pm in re.finditer(r"""\{[^{}]*?\bpath\s*:\s*['"]([^'"]*)['"]""", src):
                brace_pos = pm.start()
                block = _extract_balanced_block(src, brace_pos)
                head_part = re.split(r"\bchildren\s*:", block, maxsplit=1)[0]
                r_path = "/" + pm.group(1).strip().lstrip("/")
                comp_raw = ""
                comp_m = re.search(r"""\bcomponent\s*:\s*([A-Za-z0-9_]+)""", head_part)
                if comp_m:
                    comp_raw = comp_m.group(1)
                else:
                    lc_m = re.search(r"""import\(\s*['"]([^'"]+)['"]\s*\)""", head_part)
                    if lc_m:
                        comp_raw = lc_m.group(1)
                guards: list[str] = []
                g_m = re.search(r"""\bcanActivate\s*:\s*(\[[^\]]*\])""", head_part)
                if g_m:
                    guards.append(f"canActivate: {g_m.group(1).strip()}")
                lineno = src[:brace_pos].count("\n") + 1
                routes.append(
                    {
                        "repo": repo_name,
                        "file": rel,
                        "line": lineno,
                        "path": r_path,
                        "name": comp_raw,
                        "component": comp_raw,
                        "meta_permissions": guards,
                        "button_permissions": [],
                        "api_calls": [],
                    }
                )

        # React Router JSX <Route path="..." element={<Foo />} />
        if "<Route" in src or "react-router" in src or "createBrowserRouter" in src:
            stacks.add("frontend/react")
            for rm in re.finditer(r"""<Route\b([^>]*)/?>""", src, re.DOTALL):
                attrs = rm.group(1)
                pm = re.search(r"""\bpath\s*=\s*['"]([^'"]+)['"]""", attrs)
                if not pm:
                    continue
                r_path = pm.group(1)
                comp_sym = ""
                em = re.search(r"""(?:element|component)\s*=\s*\{?\s*<?([A-Z][A-Za-z0-9_]*)""", attrs)
                if em:
                    comp_sym = em.group(1)
                comp_raw = static_imports.get(comp_sym, comp_sym)
                comp_resolved = _resolve_fe_component_path(comp_raw, repo_path, all_fe_rels)
                if comp_resolved:
                    referenced_comps.add(comp_resolved)
                ci = comp_info.get(comp_resolved, {})
                lineno = src[: rm.start()].count("\n") + 1
                routes.append(
                    {
                        "repo": repo_name,
                        "file": rel,
                        "line": lineno,
                        "path": r_path,
                        "name": comp_sym,
                        "component": comp_resolved or comp_raw,
                        "meta_permissions": [],
                        "button_permissions": list(ci.get("button_permissions", [])),
                        "api_calls": list(ci.get("api_calls", [])),
                    }
                )

    # 补充未被 router 显式引用但包含权限指令或接口调用的视图组件
    for comp_rel, ci in sorted(comp_info.items()):
        if comp_rel in referenced_comps:
            continue
        if not ci["button_permissions"] and not ci["api_calls"]:
            continue
        routes.append(
            {
                "repo": repo_name,
                "file": comp_rel,
                "line": 1,
                "path": f"(component:{Path(comp_rel).stem})",
                "name": Path(comp_rel).stem,
                "component": comp_rel,
                "meta_permissions": [],
                "button_permissions": list(ci["button_permissions"]),
                "api_calls": list(ci["api_calls"]),
            }
        )

    return routes, stacks


_NODE_EXPRESS_ROUTE_RE = re.compile(
    r"""\b(?:app|router|expressApp)\s*\.\s*(get|post|put|delete|patch|all)\s*\(\s*['"`]([^'"`\n]+)['"`]([^;\n]*)""",
    re.IGNORECASE,
)
_NODE_ROUTER_CHAIN_RE = re.compile(
    r"""\b(?:app|router|expressApp)\s*\.\s*route\s*\(\s*['"`]([^'"`\n]+)['"`]\s*\)((?:\s*\.\s*(?:get|post|put|delete|patch|all)\s*\([^)]*\))+)""",
    re.IGNORECASE,
)
_NEST_CTRL_RE = re.compile(r"""@Controller\s*\(\s*(?:['"`]([^'"`]*)['"`])?\s*\)""")
_NEST_METHOD_RE = re.compile(r"""@(Get|Post|Put|Delete|Patch|All)\s*\(\s*(?:['"`]([^'"`]*)['"`])?\s*\)""")
_NEST_GUARD_RE = re.compile(r"""@(?:UseGuards|Roles|Permissions|RequirePermissions)\s*\(([^)]*)\)""")
_NODE_SKIP_SEGMENTS = ("frontend/", "web/", "client/", "/test/", "test/", "tests/", "e2e/", "__tests__/")


def _extract_node_backend_file(
    path: Path, repo_name: str, repo_path: Path
) -> tuple[list[dict[str, Any]], set[str]]:
    rel = str(path.relative_to(repo_path))
    low = rel.lower().replace("\\", "/")
    if any(seg in low for seg in _NODE_SKIP_SEGMENTS) or low.endswith((".spec.ts", ".test.ts", ".spec.js", ".test.js", ".d.ts")):
        return [], set()

    src = _read_text_safe(path)
    if not src:
        return [], set()

    endpoints: list[dict[str, Any]] = []
    stacks: set[str] = set()
    seen: set[tuple[str, str, int]] = set()

    # 1. NestJS (@Controller + @Get/@Post/...)
    if "@Controller" in src and ("@nestjs/" in src or _NEST_METHOD_RE.search(src)):
        stacks.add("node/nestjs")
        ctrl_m = _NEST_CTRL_RE.search(src)
        prefix = ctrl_m.group(1) if (ctrl_m and ctrl_m.group(1)) else ""
        class_guards = [g.group(0).strip() for g in _NEST_GUARD_RE.finditer(src[: ctrl_m.end()])] if ctrl_m else []
        for mm in _NEST_METHOD_RE.finditer(src):
            method = mm.group(1).upper()
            sub = mm.group(2) or ""
            lineno = src[: mm.start()].count("\n") + 1
            win_before = src[max(0, mm.start() - 300) : mm.end()]
            win_after = src[mm.end() : min(len(src), mm.end() + 260)]
            m_guards = [g.group(0).strip() for g in _NEST_GUARD_RE.finditer(win_before)]
            fn_m = re.search(r"""(?:async\s+)?([A-Za-z0-9_]+)\s*\(""", win_after)
            handler = fn_m.group(1) if fn_m else ""
            full_path = _join_url_path(prefix, sub)
            key = (method, full_path, lineno)
            if key in seen:
                continue
            seen.add(key)
            endpoints.append(
                {
                    "repo": repo_name,
                    "file": rel,
                    "line": lineno,
                    "method": method,
                    "path": full_path,
                    "handler": handler,
                    "framework": "nestjs",
                    "auth": list(dict.fromkeys([*class_guards, *m_guards])),
                    "dto_hints": [],
                }
            )

    # 2. Express / Koa (app.get/post(...) & router.route(...).get(...))
    if "express" in src.lower() or _NODE_EXPRESS_ROUTE_RE.search(src) or _NODE_ROUTER_CHAIN_RE.search(src):
        for rm in _NODE_EXPRESS_ROUTE_RE.finditer(src):
            method = rm.group(1).upper()
            route_path = rm.group(2).strip()
            if not route_path.startswith("/") or route_path.endswith((".html", ".js", ".css", ".png", ".ico")):
                continue
            rest = rm.group(3) or ""
            if method == "GET" and "," not in rest and not rest.strip().startswith(","):
                continue
            lineno = src[: rm.start()].count("\n") + 1
            stacks.add("node/express")
            auth_hints = re.findall(r"""\b(?:security\.[A-Za-z0-9_]+|auth[A-Za-z0-9_]*|require[A-Za-z0-9_]*|isAdmin|isAuthorized)\b""", rest)
            handler_parts = [p.strip() for p in rest.lstrip(",").split(",") if p.strip()]
            handler = handler_parts[-1].rstrip("); ")[:120] if handler_parts else ""
            key = (method, route_path, lineno)
            if key in seen:
                continue
            seen.add(key)
            endpoints.append(
                {
                    "repo": repo_name,
                    "file": rel,
                    "line": lineno,
                    "method": "ANY" if method == "ALL" else method,
                    "path": route_path,
                    "handler": handler,
                    "framework": "express",
                    "auth": list(dict.fromkeys(auth_hints)),
                    "dto_hints": [],
                }
            )
        for cm in _NODE_ROUTER_CHAIN_RE.finditer(src):
            route_path = cm.group(1).strip()
            if not route_path.startswith("/"):
                continue
            chain_tail = cm.group(2) or ""
            lineno = src[: cm.start()].count("\n") + 1
            stacks.add("node/express")
            for sub_m in re.finditer(
                r"""\.\s*(get|post|put|delete|patch|all)\s*\(([^)]*)\)""",
                chain_tail,
                re.IGNORECASE,
            ):
                method = sub_m.group(1).upper()
                rest = sub_m.group(2) or ""
                auth_hints = re.findall(
                    r"""\b(?:security\.[A-Za-z0-9_]+|auth[A-Za-z0-9_]*|require[A-Za-z0-9_]*|isAdmin|isAuthorized)\b""",
                    rest,
                )
                key = (method, route_path, lineno)
                if key in seen:
                    continue
                seen.add(key)
                endpoints.append(
                    {
                        "repo": repo_name,
                        "file": rel,
                        "line": lineno,
                        "method": "ANY" if method == "ALL" else method,
                        "path": route_path,
                        "handler": rest.strip().rstrip("); ")[:120],
                        "framework": "express",
                        "auth": list(dict.fromkeys(auth_hints)),
                        "dto_hints": [],
                    }
                )

    return endpoints, stacks


# ---------------------------------------------------------------- 单仓扫描与缓存


def _scan_single_repo(repo_name: str, repo_path: Path) -> dict[str, Any]:
    files = _walk_repo_files(repo_path)
    py_files = [p for p in files if p.suffix.lower() == ".py"]
    java_files = [p for p in files if p.suffix.lower() in (".java", ".kt")]
    go_files = [p for p in files if p.suffix.lower() == ".go"]
    fe_files = [p for p in files if p.suffix.lower() in (".vue", ".ts", ".tsx", ".js", ".jsx")]
    node_be_files = [p for p in files if p.suffix.lower() in (".ts", ".js", ".mjs")]

    stacks: set[str] = set()
    backend_apis: list[dict[str, Any]] = []
    frontend_routes: list[dict[str, Any]] = []

    if py_files:
        py_dtos = _collect_python_dtos(py_files)
        for p in py_files:
            eps, st = _extract_python_file(p, repo_name, repo_path, py_dtos)
            backend_apis.extend(eps)
            stacks.update(st)

    if java_files:
        java_dtos = _collect_java_dtos(java_files)
        for p in java_files:
            eps, st = _extract_spring_file(p, repo_name, repo_path, java_dtos)
            backend_apis.extend(eps)
            stacks.update(st)

    if go_files:
        for p in go_files:
            eps, st = _extract_go_file(p, repo_name, repo_path)
            backend_apis.extend(eps)
            stacks.update(st)

    if node_be_files:
        for p in node_be_files:
            eps, st = _extract_node_backend_file(p, repo_name, repo_path)
            backend_apis.extend(eps)
            stacks.update(st)

    if fe_files:
        fe_routes, st = _extract_frontend_repo(fe_files, repo_name, repo_path)
        frontend_routes.extend(fe_routes)
        stacks.update(st)

    return {
        "repo": repo_name,
        "path": str(repo_path),
        "files_scanned": len(files),
        "tech_stacks": sorted(stacks),
        "backend_apis": backend_apis,
        "frontend_routes": frontend_routes,
        "cached_at": datetime.now(UTC).isoformat(),
    }


def _probe_openapi_specs(
    base_urls: dict[str, str] | None,
    allowed_hosts: list[str] | None,
    out_dir: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not base_urls:
        return [], []
    allowed = {h.strip().lower() for h in (allowed_hosts or []) if h and h.strip()}
    if not allowed:
        return [], []

    openapi_dir = out_dir / "openapi"
    specs: list[dict[str, Any]] = []
    probes: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for surface, raw_url in base_urls.items():
        base = (raw_url or "").strip().rstrip("/")
        if not base:
            continue
        parsed = urlparse(base)
        host = (parsed.hostname or "").lower()
        if not host or host not in allowed:
            probes.append({"surface": surface, "base_url": base, "ok": False, "error": "不在 allowed_hosts 白名单内，已跳过"})
            continue
        if base in seen_urls:
            continue
        seen_urls.add(base)

        hit = False
        last_err = ""
        for ep in OPENAPI_ENDPOINTS:
            target = f"{base}{ep}"
            try:
                resp = httpx.get(target, timeout=4.0, follow_redirects=True)
                if resp.status_code != 200:
                    last_err = f"HTTP {resp.status_code}"
                    continue
                data = resp.json()
                if not isinstance(data, dict) or not any(k in data for k in ("openapi", "swagger", "paths")):
                    last_err = "响应不是有效的 OpenAPI/Swagger JSON"
                    continue
                openapi_dir.mkdir(parents=True, exist_ok=True)
                fname = f"{_safe_slug(surface)}.json"
                dest = openapi_dir / fname
                dest.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                paths_obj = data.get("paths") if isinstance(data.get("paths"), dict) else {}
                item = {
                    "surface": surface,
                    "base_url": base,
                    "endpoint": ep,
                    "url": target,
                    "ok": True,
                    "paths_count": len(paths_obj),
                    "file": f"openapi/{fname}",
                    "title": (data.get("info") or {}).get("title", "") if isinstance(data.get("info"), dict) else "",
                }
                specs.append(item)
                probes.append(item)
                hit = True
                break
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
        if not hit:
            probes.append({"surface": surface, "base_url": base, "ok": False, "error": last_err or "未发现 OpenAPI 端点"})

    return specs, probes


def _render_backend_apis_md(apis: list[dict[str, Any]]) -> str:
    lines = [
        f"# 后端接口语义图谱（共 {len(apis)} 个端点）\n",
        "> 提示：接口路径、HTTP 方法、权限注解与 DTO 结构来自本地源码静态全量扫描；**仅用于确定“怎么调”，业务真值请以需求文档与业务规则为准**。\n",
    ]
    if not apis:
        lines.append("未在已挂载代码仓中静态识别到后端接口路由。\n")
        return "\n".join(lines)

    by_repo: dict[str, list[dict[str, Any]]] = {}
    for ep in apis:
        by_repo.setdefault(ep["repo"], []).append(ep)

    for repo_name, items in by_repo.items():
        lines.append(f"## 仓库：{repo_name}（{len(items)} 个接口）\n")
        lines.append("| 方法 | 路径 | 权限/依赖注解 | 源码定位 | DTO / 入参提示 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for ep in items:
            auth_s = "; ".join(ep.get("auth") or []) or "-"
            dto_s = "; ".join(ep.get("dto_hints") or []) or "-"
            loc = f"`{ep['repo']}:{ep['file']}:L{ep['line']}`"
            esc = lambda s: s.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{ep['method']}` | `{esc(ep['path'])}` | {esc(auth_s)} | {loc} | {esc(dto_s)} |")
        lines.append("")
    return "\n".join(lines)


def _render_frontend_routes_md(routes: list[dict[str, Any]]) -> str:
    lines = [
        f"# 前端路由与按钮权限图谱（共 {len(routes)} 条路由/视图）\n",
    ]
    if not routes:
        lines.append("未在已挂载代码仓中静态识别到前端路由或权限指令。\n")
        return "\n".join(lines)

    lines.append("| 仓库 | 路由 Path | 组件路径 | 路由 Meta 权限 | 页面按钮权限指令 | 关联 API 调用 | 源码定位 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    esc = lambda s: s.replace("|", "\\|").replace("\n", " ")
    for r in routes:
        meta_p = ", ".join(r.get("meta_permissions") or []) or "-"
        btn_p = ", ".join(r.get("button_permissions") or []) or "-"
        apis_s = ", ".join(r.get("api_calls") or []) or "-"
        loc = f"`{r['repo']}:{r['file']}:L{r['line']}`"
        lines.append(
            f"| {esc(r['repo'])} | `{esc(r['path'])}` | `{esc(r.get('component') or '-')}` | "
            f"{esc(meta_p)} | {esc(btn_p)} | {esc(apis_s)} | {loc} |"
        )
    lines.append("")
    return "\n".join(lines)


def _render_summary_md(
    repo_summaries: list[dict[str, Any]],
    total_apis: int,
    total_routes: int,
    openapi_specs: list[dict[str, Any]],
    openapi_probes: list[dict[str, Any]],
) -> str:
    lines = [
        "# 全仓代码语义契约索引摘要 (`code_map`)\n",
        f"- 后端接口总数：**{total_apis}**",
        f"- 前端路由/权限视图总数：**{total_routes}**",
        f"- 在线 OpenAPI 实时契约：**{len(openapi_specs)}** 个\n",
        "## 各仓库扫描概况\n",
        "| 仓库 | 技术栈 | 扫描文件数 | 后端接口 | 前端路由 | Commit HEAD | 缓存命中 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for rs in repo_summaries:
        stacks = ", ".join(rs.get("tech_stacks") or []) or "-"
        sha = (rs.get("head_sha") or "")[:8] or "nogit"
        hit = "命中" if rs.get("cache_hit") else "新建"
        lines.append(
            f"| {rs['name']} | {stacks} | {rs['files_scanned']} | {rs['backend_apis_count']} | "
            f"{rs['frontend_routes_count']} | `{sha}` | {hit} |"
        )
    lines.append("")
    if openapi_probes:
        lines.append("## 在线 OpenAPI / Swagger 探测状态\n")
        for p in openapi_probes:
            if p.get("ok"):
                lines.append(f"- `{p['surface']}`: 成功抓取 `{p['url']}`（{p['paths_count']} 个路径，已存至 `{p['file']}`）")
            else:
                lines.append(f"- `{p['surface']}` (`{p.get('base_url', '')}`): 未抓取（{p.get('error', '')}）")
        lines.append("")
    lines.append("## 详细文件\n")
    lines.append("- `backend_apis.md` / `backend_apis.json`：全量后端接口、鉴权注解与 DTO 提示")
    lines.append("- `frontend_routes.md` / `frontend_routes.json`：全量前端路由、页面按钮权限与 API 映射")
    lines.append("- `openapi/<surface>.json`：在线抓取的 OpenAPI 实时契约（如有）\n")
    return "\n".join(lines)


def _code_map_cache_root(project_id: str) -> Path:
    return workspace_root() / "context_cache" / project_id / "code_map"


def collect_repo_code_map(
    repos: list[dict[str, Any]],
    out_dir: Path,
    project_id: str,
    base_urls: dict[str, str] | None = None,
    allowed_hosts: list[str] | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """全仓扫描并物化代码语义图谱到 out_dir，支持按 `<repo_name>_<head_sha>` 持久化缓存复用。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    cache_root = _code_map_cache_root(project_id)
    cache_root.mkdir(parents=True, exist_ok=True)

    all_backend_apis: list[dict[str, Any]] = []
    all_frontend_routes: list[dict[str, Any]] = []
    repo_summaries: list[dict[str, Any]] = []
    cache_hits = 0

    for raw_repo in repos:
        r = _repo_entry_norm(raw_repo)
        repo_name = r["name"]
        lp = r["local_path"]
        if not lp or not Path(lp).exists():
            repo_summaries.append(
                {
                    "name": repo_name,
                    "path": lp,
                    "head_sha": "",
                    "cache_hit": False,
                    "files_scanned": 0,
                    "backend_apis_count": 0,
                    "frontend_routes_count": 0,
                    "tech_stacks": [],
                    "error": "本地路径不存在",
                }
            )
            continue

        rp = Path(lp).resolve()
        git_info = inspect_repo_git(rp)
        head_sha = git_info.get("head_sha") or ""
        snapshot_id = raw_repo.get("snapshot_id") if isinstance(raw_repo, dict) else None
        if snapshot_id:
            # 版本包不可覆盖，用快照 ID 直接定位缓存，避免每次过一遍几万个文件。
            cache_key = f"snapshot_{snapshot_id}"
        elif head_sha:
            cache_key = f"{_safe_slug(repo_name)}_{head_sha}"
            if git_info.get("dirty"):
                cache_key += f"_dirty_{_nogit_fingerprint(_walk_repo_files(rp), rp)[:8]}"
        else:
            cache_key = f"{_safe_slug(repo_name)}_{_nogit_fingerprint(_walk_repo_files(rp), rp)}"

        repo_cache_dir = cache_root / cache_key
        cache_file = repo_cache_dir / "repo_code_map.json"

        data: dict[str, Any] | None = None
        hit = False
        if not force_refresh and cache_file.exists():
            try:
                loaded = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and "backend_apis" in loaded and "frontend_routes" in loaded:
                    data = loaded
                    hit = True
                    cache_hits += 1
            except Exception:  # noqa: BLE001
                data = None

        if data is None:
            data = _scan_single_repo(repo_name, rp)
            repo_cache_dir.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

        all_backend_apis.extend(data.get("backend_apis") or [])
        all_frontend_routes.extend(data.get("frontend_routes") or [])
        repo_summaries.append(
            {
                "name": repo_name,
                "path": str(rp),
                "head_sha": head_sha,
                "cache_key": cache_key,
                "cache_hit": hit,
                "files_scanned": int(data.get("files_scanned") or 0),
                "backend_apis_count": len(data.get("backend_apis") or []),
                "frontend_routes_count": len(data.get("frontend_routes") or []),
                "tech_stacks": list(data.get("tech_stacks") or []),
                "cached_at": data.get("cached_at", ""),
            }
        )

    openapi_specs, openapi_probes = _probe_openapi_specs(base_urls, allowed_hosts, out)
    risk_hints = collect_repo_risk_hints(repos, all_backend_apis)

    (out / "backend_apis.json").write_text(
        json.dumps(all_backend_apis, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out / "backend_apis.md").write_text(_render_backend_apis_md(all_backend_apis), encoding="utf-8")
    (out / "frontend_routes.json").write_text(
        json.dumps(all_frontend_routes, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out / "frontend_routes.md").write_text(_render_frontend_routes_md(all_frontend_routes), encoding="utf-8")
    (out / "code_risk_hints.json").write_text(
        json.dumps(risk_hints, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out / "code_risk_hints.md").write_text(_render_risk_hints_md(risk_hints), encoding="utf-8")
    (out / "SUMMARY.md").write_text(
        _render_summary_md(
            repo_summaries,
            len(all_backend_apis),
            len(all_frontend_routes),
            openapi_specs,
            openapi_probes,
        ),
        encoding="utf-8",
    )

    generated_at = datetime.now(UTC).isoformat()
    meta = {
        "out_dir": str(out),
        "repos": repo_summaries,
        "backend_apis_count": len(all_backend_apis),
        "frontend_routes_count": len(all_frontend_routes),
        "risk_hints_count": len(risk_hints),
        "openapi_count": len(openapi_specs),
        "openapi_specs": openapi_specs,
        "openapi_probes": openapi_probes,
        "cache_hits": cache_hits,
        "generated_at": generated_at,
    }
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    # 同步一份最新聚合元信息到缓存根目录，便于 context-status 快速读取
    (cache_root / "_latest_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


# ---------------------------------------------------------------- 灰盒源码静态高危验证线索（防御性 QA 索引）

_RISK_SENSITIVE_PATH_RE = re.compile(
    r"/(?:admin|manage|users|ftp|metrics|config|configuration|wallet|wallets|cards|"
    r"b2b|export|logs|support|orders|basket|baskets|memories|recycles|complaints|"
    r"erasure|data-export|deluxe|membership|address|addresses|payment|payments|checkout|invoice|invoices)(?:/|$)",
    re.IGNORECASE,
)
_RISK_PUBLIC_WRITE_PATH_RE = re.compile(
    r"/(?:login|signin|register|signup|logout|captcha|sms|health|ping|search|public|webhook|reset-password)(?:/|$)",
    re.IGNORECASE,
)
_RISK_RAW_QUERY_RE = re.compile(
    r"""(?:sequelize\.query\s*\(\s*(?:`[^`\n]*\$\{|['"][^'"\n]*['"]\s*\+)|"""
    r"""\.execute\s*\(\s*f['"]|"""
    r"""\bSELECT\b[^\n;]{0,120}['"`]\s*\+\s*[A-Za-z_]|"""
    r"""\$where\b)""",
    re.IGNORECASE,
)
_RISK_MASS_ASSIGN_RE = re.compile(
    r"""(?:\.(?:create|build|update)\s*\(\s*req\.body\b|Object\.assign\s*\([^,\n]+,\s*req\.body\b)""",
    re.IGNORECASE,
)
_RISK_REDIRECT_OR_PATH_RE = re.compile(
    r"""(?:res\.redirect\s*\([^;\n]*req\.(?:query|body|params)|res\.(?:sendFile|download)\s*\([^;\n]*req\.(?:query|params))""",
    re.IGNORECASE,
)
_RISK_BACKEND_EXTS = frozenset({".py", ".ts", ".js", ".java", ".go"})
_RISK_SKIP_DIR_FRAGMENTS = (
    "frontend/",
    "web/",
    "client/",
    "node_modules/",
    "dist/",
    "build/",
    "vendor/",
    "/test/",
    "test/",
    "tests/",
    "e2e/",
    "__tests__/",
)


def collect_repo_risk_hints(
    repos: list[dict[str, Any]],
    backend_apis: list[dict[str, Any]],
    *,
    max_hints: int = 300,
) -> list[dict[str, Any]]:
    """对后端路由与源码执行轻量防御性静态风险线索扫描，供测试用例动态实证（零破坏性载荷）。"""
    hints: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int, str]] = set()

    def _add(item: dict[str, Any]) -> None:
        key = (
            str(item.get("repo") or ""),
            str(item.get("file") or ""),
            int(item.get("line") or 0),
            str(item.get("kind") or ""),
        )
        if key in seen:
            return
        seen.add(key)
        hints.append(item)

    # Rule 1: 路由表缺失鉴权提示（高敏路径或非公开写接口）
    for ep in backend_apis:
        if ep.get("auth"):
            continue
        method = str(ep.get("method") or "GET").upper()
        path = str(ep.get("path") or "")
        if not path:
            continue
        is_sensitive_path = bool(_RISK_SENSITIVE_PATH_RE.search(path))
        is_unprotected_write = method in ("POST", "PUT", "DELETE", "PATCH") and not _RISK_PUBLIC_WRITE_PATH_RE.search(
            path
        )
        if not (is_sensitive_path or is_unprotected_write):
            continue
        _add(
            {
                "kind": "missing_route_auth",
                "severity": "high",
                "repo": str(ep.get("repo") or ""),
                "file": str(ep.get("file") or ""),
                "line": int(ep.get("line") or 0),
                "endpoint": f"{method} {path}",
                "snippet": str(ep.get("handler") or "")[:180],
                "qa_goal": "验证匿名及越权低权账号调用时是否严格返回 401/403，跨用户资源 ID 操作是否校验归属",
            }
        )

    # Rule 2-4: 后端源码防御性静态模式扫描
    for raw_repo in repos:
        r = _repo_entry_norm(raw_repo)
        lp = r["local_path"]
        if not lp:
            continue
        rp = Path(lp).resolve()
        if not rp.exists() or not rp.is_dir():
            continue
        repo_name = r["name"]
        for fp in _walk_repo_files(rp):
            if fp.suffix.lower() not in _RISK_BACKEND_EXTS:
                continue
            rel = str(fp.relative_to(rp)).replace("\\", "/")
            low = rel.lower()
            if any(seg in low for seg in _RISK_SKIP_DIR_FRAGMENTS) or low.endswith(
                (".spec.ts", ".test.ts", ".spec.js", ".test.js", ".d.ts")
            ):
                continue
            src = _read_text_safe(fp)
            if not src:
                continue
            for lineno, line_text in enumerate(src.splitlines(), start=1):
                stripped = line_text.strip()
                if not stripped or stripped.startswith(("//", "#", "/*", "*")):
                    continue
                if _RISK_RAW_QUERY_RE.search(line_text):
                    _add(
                        {
                            "kind": "raw_query_interpolation",
                            "severity": "high",
                            "repo": repo_name,
                            "file": rel,
                            "line": lineno,
                            "endpoint": "",
                            "snippet": stripped[:180],
                            "qa_goal": "验证特殊字符与边界查询参数已参数化绑定，不得触发 500 数据库异常或泄露未授权记录",
                        }
                    )
                if _RISK_MASS_ASSIGN_RE.search(line_text):
                    _add(
                        {
                            "kind": "unfiltered_mass_assignment",
                            "severity": "medium",
                            "repo": repo_name,
                            "file": rel,
                            "line": lineno,
                            "endpoint": "",
                            "snippet": stripped[:180],
                            "qa_goal": "验证请求体附加特权字段（如 role/isAdmin/balance/UserId/deluxeToken）时服务端必须忽略或 400/403 拒绝",
                        }
                    )
                if _RISK_REDIRECT_OR_PATH_RE.search(line_text):
                    _add(
                        {
                            "kind": "unvalidated_path_or_redirect",
                            "severity": "medium",
                            "repo": repo_name,
                            "file": rel,
                            "line": lineno,
                            "endpoint": "",
                            "snippet": stripped[:180],
                            "qa_goal": "验证跳转地址白名单与文件路径边界校验，非白名单跳转或非法路径参数必须返回 400/403",
                        }
                    )

    sev_rank = {"high": 0, "medium": 1, "low": 2}
    hints.sort(key=lambda h: (sev_rank.get(h["severity"], 9), h["kind"], h["file"], h["line"]))
    return hints[: max(1, max_hints)]


def _render_risk_hints_md(hints: list[dict[str, Any]]) -> str:
    lines = [
        f"# 灰盒源码静态高危验证线索（共 {len(hints)} 条）\n",
        "> 以上线索由静态分析自动定位，仅作测试设计制导；**必须通过真实 HTTP/UI 测试断言动态实证后才可确认为缺陷**。\n",
    ]
    if not hints:
        lines.append("> 暂未检测到明显的静态风险模式。\n")
        return "\n".join(lines)
    lines.append("| 级别 | 风险类型 | 源码位置 | 关联接口 | QA 验证目标 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for h in hints:
        loc = f"`{h['repo']}:{h['file']}:{h['line']}`" if h.get("repo") else f"`{h['file']}:{h['line']}`"
        ep = f"`{h['endpoint']}`" if h.get("endpoint") else "-"
        lines.append(f"| `{h['severity']}` | `{h['kind']}` | {loc} | {ep} | {h['qa_goal']} |")
    lines.append("")
    return "\n".join(lines)


def get_code_map_cache_status(project_id: str, repos: list[dict[str, Any]]) -> dict[str, Any]:
    """只读查看项目 code_map 缓存状态（不触发全仓重扫）。"""
    cache_root = _code_map_cache_root(project_id)
    latest_meta_path = cache_root / "_latest_meta.json"
    latest_meta: dict[str, Any] = {}
    if latest_meta_path.exists():
        try:
            latest_meta = json.loads(latest_meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            latest_meta = {}

    repo_statuses: list[dict[str, Any]] = []
    total_apis = 0
    total_routes = 0
    any_cached = False
    latest_ts = ""

    for raw_repo in repos:
        r = _repo_entry_norm(raw_repo)
        repo_name = r["name"]
        head_sha = str(raw_repo.get("head_sha") or "") if isinstance(raw_repo, dict) else ""
        git_info: dict[str, Any] = {}
        if r["local_path"] and Path(r["local_path"]).exists():
            git_info = inspect_repo_git(Path(r["local_path"]))
            if not head_sha:
                head_sha = git_info.get("head_sha") or ""

        cached_data: dict[str, Any] | None = None
        snapshot_id = raw_repo.get("snapshot_id") if isinstance(raw_repo, dict) else None
        if snapshot_id or head_sha:
            key = f"snapshot_{snapshot_id}" if snapshot_id else f"{_safe_slug(repo_name)}_{head_sha}"
            if git_info.get("dirty") and r["local_path"] and Path(r["local_path"]).exists():
                rp_local = Path(r["local_path"]).resolve()
                key += f"_dirty_{_nogit_fingerprint(_walk_repo_files(rp_local), rp_local)[:8]}"
            cf = cache_root / key / "repo_code_map.json"
            if cf.exists():
                try:
                    cached_data = json.loads(cf.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    cached_data = None
        else:
            # 寻找该仓库名下最新缓存文件
            prefix = f"{_safe_slug(repo_name)}_"
            if cache_root.exists():
                candidates = sorted(
                    (d for d in cache_root.iterdir() if d.is_dir() and d.name.startswith(prefix)),
                    key=lambda d: d.stat().st_mtime,
                    reverse=True,
                )
                for d in candidates:
                    cf = d / "repo_code_map.json"
                    if cf.exists():
                        try:
                            cached_data = json.loads(cf.read_text(encoding="utf-8"))
                            break
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("skip corrupt code_map cache %s: %s", cf, exc)
                            continue

        if cached_data:
            any_cached = True
            apis_cnt = len(cached_data.get("backend_apis") or [])
            routes_cnt = len(cached_data.get("frontend_routes") or [])
            total_apis += apis_cnt
            total_routes += routes_cnt
            cat = str(cached_data.get("cached_at") or "")
            latest_ts = max(latest_ts, cat)
            repo_statuses.append(
                {
                    "name": repo_name,
                    "head_sha": head_sha,
                    "cached": True,
                    "files_scanned": int(cached_data.get("files_scanned") or 0),
                    "backend_apis_count": apis_cnt,
                    "frontend_routes_count": routes_cnt,
                    "tech_stacks": list(cached_data.get("tech_stacks") or []),
                    "cached_at": cat,
                }
            )
        else:
            repo_statuses.append(
                {
                    "name": repo_name,
                    "head_sha": head_sha,
                    "cached": False,
                    "files_scanned": 0,
                    "backend_apis_count": 0,
                    "frontend_routes_count": 0,
                    "tech_stacks": [],
                    "cached_at": "",
                }
            )

    openapi_specs = list(latest_meta.get("openapi_specs") or []) if isinstance(latest_meta, dict) else []
    return {
        "cached": any_cached,
        "backend_apis_count": total_apis,
        "frontend_routes_count": total_routes,
        "openapi_count": len(openapi_specs),
        "openapi_specs": openapi_specs,
        "repos": repo_statuses,
        "cached_at": latest_ts or str(latest_meta.get("generated_at") or ""),
    }

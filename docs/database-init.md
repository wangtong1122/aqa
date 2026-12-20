# AQA 数据库初始化（MySQL 8.0）

API 启动只加载配置和初始化连接池。建表、创建初始账号、写入默认数据和修复历史基线由部署人员显式执行。重启服务不会重置密码，也不会恢复被删除的默认数据。

| 使用场景 | 执行顺序 |
| --- | --- |
| 生产或共享环境的新库 | 建表 → 在同一数据库连接设置管理员密码哈希并执行 [init_data.sql](sql/init_data.sql) → 核验 |
| 隔离的本地开发新库 | 建表 → [dev_users.sql](sql/dev_users.sql) → [init_data.sql](sql/init_data.sql) → 核验 |
| 历史库升级 | 备份 → 执行所需增量迁移 → 检查基线，按需执行 [backfill_baselines.sql](sql/backfill_baselines.sql) |
| 已有库数据齐全 | 无需重复初始化 |

所有数据脚本均在选定的 AQA 平台库中执行。先确认 `SELECT DATABASE();` 的结果。使用独立连接，暂停并发写入，按顺序单次执行。不要启用遇错继续的选项。发生错误时停止执行，回滚未提交事务并关闭连接，再处理报错。

## 1. 建表或升级

Kubernetes 环境可由运维按[部署操作单](../deploy/k8s/README.md)手动创建 `aqa-migrate-job`，复用 API 镜像执行 `alembic upgrade head`。迁移成功后直接核验版本并按需初始化基础数据，不再执行下方 DDL。

选择 DBA 离线迁移时，空库可在仓库根目录生成离线 DDL，审核后用 MySQL 客户端执行。发布目录已包含 `init.sql` 时直接使用该文件。

```bash
uv run --locked aqa db sql > init.sql
mysql -h HOST -u USER -p --default-character-set=utf8mb4 aqa_platform < init.sql
```

下文的 `HOST`、`USER` 和 `aqa_platform` 按环境替换。已建库时查询 `SELECT version_num FROM alembic_version;`，只执行与起始版本匹配的增量脚本。例如从 `0013` 升至 `0014` 时可用 `uv run --locked aqa db sql 0013:0014` 导出。切勿在已有库重放全量 DDL。

## 2. 生产或共享环境

在可信终端使用项目的 `hash_password` 生成 Argon2id 哈希。以下命令交互式读取管理员密码。使用独立强密码，妥善保管哈希，不要将其提交到仓库。

```bash
uv run --locked python - <<'PY'
from getpass import getpass
from aqa.db.auth_hash import hash_password

password = getpass("新管理员密码 ")
if not password or password == "Admin@123456" or password.startswith("REPLACE_"):
    raise SystemExit("请使用独立的管理员密码")
if password != getpass("再次输入密码 "):
    raise SystemExit("两次输入不一致")
print(hash_password(password))
PY
```

从仓库根目录打开 `mysql -h HOST -u USER -p --default-character-set=utf8mb4 aqa_platform`。把下面单引号内的占位文字替换为上一步的完整输出，再在**同一连接**执行。使用数据库 GUI 时，先执行 SET，再在同一会话中运行脚本全文。发布包内脚本与 `init.sql` 同级，按实际路径调整 SOURCE。

```sql
SET @aqa_admin_hash = '替换为完整的 Argon2id 哈希';
SOURCE docs/sql/init_data.sql
```

| 表 | 写入条件和内容 |
| --- | --- |
| `users` | 仅当缺少 `admin` 时创建已启用的平台管理员。缺少哈希或格式不匹配会报 `password_hash cannot be null`。已有同名用户的密码、角色和状态均保留 |
| `review_checklists` | 只有缺少全局默认项时才写入完整六项评审清单，包含提示词和 JSON 条目 |
| `report_templates` | 只有缺少全局默认项时才写入完整的 Jinja2 报告模板 |
| `resource_quotas` | 迁移 `0009` 已创建 `global` 行。若缺失则补回默认容量 4，保留已有配额 |

脚本不导入业务项目、测试账号或模型密钥。初次登录后由管理员在「AI 模型」页面设置所需模型。`AQA_ADMIN_PASSWORD` 不再控制 API 启动行为。重复执行基础脚本会补齐缺失项，包括有意删除的全局默认项，升级时请按需执行。

## 3. 本地开发

仅在隔离开发库执行。以下命令使用仓库默认 Compose 服务，在仓库根目录运行。已经建表的库跳过 `alembic upgrade head` 或按实际版本升级。

```bash
docker compose up -d --wait mysql redis
uv run --locked alembic upgrade head
cat docs/sql/dev_users.sql docs/sql/init_data.sql | docker compose exec -T mysql \
  sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql --default-character-set=utf8mb4 -u"$MYSQL_USER" "$MYSQL_DATABASE"'
```

开发脚本只补缺失的 `admin` 和 `qa_wang`，对应密码分别为 `Admin@123456` 和 `Qa@123456`。固定密码已公开，禁止在生产或共享库执行。使用自选密码时跳过开发脚本，按第 2 节初始化。

## 4. 历史项目基线

新建项目时 API 会在同一事务内创建基线。存量项目先检查以下结果。每个项目应恰有一个基线，查不到记录即正常。

```sql
SELECT p.id, p.name, COUNT(v.id) AS baseline_count
FROM projects AS p
LEFT JOIN versions AS v ON v.project_id = p.id AND v.is_baseline = 1
GROUP BY p.id, p.name
HAVING COUNT(v.id) <> 1;
```

对缺少基线的项目，确认名为 `develop_基线版本` 的旧版本可以转为聚合视图，再执行 [backfill_baselines.sql](sql/backfill_baselines.sql)。脚本优先标记同名版本，无同名版本时才新增。已有基线的项目会跳过。多条基线需要人工核对，脚本不合并或删除版本。执行后再次运行上面的检查。

## 5. 验收

```sql
SELECT version_num FROM alembic_version;
SELECT username, role, is_active FROM users WHERE username IN ('admin', 'qa_wang');
SELECT scope, capacity FROM resource_quotas WHERE scope = 'global';
SELECT name, JSON_LENGTH(items) AS item_count FROM review_checklists
WHERE project_id IS NULL AND is_default = 1;
SELECT name, CHAR_LENGTH(template_md) AS template_length FROM report_templates
WHERE project_id IS NULL AND is_default = 1;
```

生产新库应有可用的 `admin`、一条全局配额、六项评审清单和非空报告模板。启动 API 后检查 `/api/v1/ready`，再登录验证管理员权限。就绪探针只检查数据库可用性与关键表结构，不保证已创建账号。

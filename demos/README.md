# 在 AQA 手动接入商城、仓储和客服

可以直接双击 [guide/index.html](guide/index.html)，也可以在服务启动后打开[接入资料页](http://127.0.0.1:4824/)。双击打开时，页面按自身位置定位项目和相邻的 `files/` 目录，请保留原目录结构。资料页支持切换项目、点击字段值复制、下载需求和两个版本的源码。[AQA 项目管理](http://127.0.0.1:4811/projects)和业务页面仍需要各自的服务运行。资料页不调用 AQA 接口。

| 业务入口 | 项目 ID / 前缀 | 代码库名称 | MySQL 库名及别名 | 只读账号 | 需求 |
| --- | --- | --- | --- | --- | --- |
| [青禾商城](http://127.0.0.1:4821/) | `demo-shop` / `SHOP` | `shop` | `demo_shop` | `shop_ro` | [shop.md](files/shop.md) |
| [方格仓储](http://127.0.0.1:4822/) | `demo-stock` / `STOCK` | `stock` | `demo_stock` | `stock_ro` | [stock.md](files/stock.md) |
| [回声客服](http://127.0.0.1:4823/) | `demo-tickets` / `TICKET` | `tickets` | `demo_tickets` | `tickets_ro` | [tickets.md](files/tickets.md) |

## 目录怎么用

- `shop/`、`stock/`、`tickets/` 是三个可独立提交的 Git 仓库。AQA 分析、Docker 运行、日常改代码都用这三个目录。
- `files/` 放需求原件和两个版本的 ZIP。资料页直接提供这些文件。ZIP 是固定快照，编辑本地源码不会改写它们。
- `guide/` 是接入资料页。部署配置和 MySQL 初始化文件位于本目录根部。

## 以青禾商城为例

1. 在「项目管理」新建项目，复制项目名称、ID 和前缀。测试环境地址填 `http://127.0.0.1:4821`，测试账号留空。
2. 点击「添加代码库」，名称填 `shop`，类型选「前后端一体」。从资料页复制本地代码路径，指向 `demos/shop` 的绝对路径。Git 地址留空。该目录是独立 Git 仓库，分支为 `main`。不要填 AQA 根目录。
3. 点击「添加测试数据库」，别名和库名均填 `demo_shop`，地址填 `127.0.0.1`，端口填 `3318`，用户名填 `shop_ro`。三个只读账号的本地演示密码均为 `DemoRead_2026`，权限限定在各自的业务库。这里的地址适用于宿主机运行的 AQA API。
4. 点击 **「创建项目」**。进入「测试数据库（只读）」点击「测连通」。在「系统入口」保留自动创建的 `web` 入口，另加类型为 API、代号为 `api` 的入口，地址同上。
5. 只分析当前版本时创建 `v1.1` 子版本即可。若想比较两个版本，先建 `v1.0` 并在「版本目录 → 源码包 / ZIP」上传 `shop-v1.0.zip`，再建 `v1.1` 上传 `shop-v1.1.zip`。两次仓库名均为 `shop`，应识别出 `app.py` 有修改。ZIP 只含源码快照，提交历史通过本地 Git 仓库查看。上传不会切换已部署的版本。
6. 切到 `v1.1`，在[需求文档](http://127.0.0.1:4811/requirements)上传 `shop.md`，核对解析结果。项目详情底部可查看代码仓和只读库的上下文状态，需要时点击「一键刷新上下文缓存」。生成规则、设计用例、执行测试等操作由你按需发起。

## 如何对照业务行为

当前运行的都是 v1.1 提测版，各保留一处业务偏差。先按需求判断预期，再核对页面、接口响应、数据库和源码。接口文档位于各项目的 `/docs`。

- 商城用 99.99、100、100.01 元各试算一次，运费固定为 3 元。提交订单后按订单号核对 `orders.payable`，库里金额单位为分。
- 仓库新建商品，保持同一订单号和数量连续预留两次。对比 `products.remaining` 与 `reservations` 的数量合计。
- 客服新建工单并标记解决，再点「刷新客户进度」。对比 `tickets` 的两个状态字段与 `ticket_events` 事件。两个角色共用演示页面，不涉及真实登录。

## 服务管理

资料页已能打开时无需再执行命令。项目和需求保存在你所连接的 AQA 平台中，业务数据单独保存在 Docker 卷中。停止服务会保留数据。

```bash
docker compose -f demos/compose.yaml stop
docker compose -f demos/compose.yaml up -d --wait
```

在新机器首次准备时，先按[本地启动说明](../README.md#3-快速启动本地开发)准备 AQA 与 `aqa-v2-sandbox:latest` 镜像。然后在仓库根目录执行下面两行。准备程序只创建本地仓库和资料，不创建 AQA 项目，不触发任何测试。

```bash
uv run --locked python demos/prepare.py
docker compose -f demos/compose.yaml up -d --wait
```

首次准备从 `files/` 的 ZIP 恢复两个版本，已有仓库会原样保留。AQA 主仓库忽略三个独立工作目录，修改业务代码后请在对应项目内提交和备份。修改 Python 代码后可在 AQA 根目录执行 `docker compose -f demos/compose.yaml restart shop` 重启商城，其他项目替换服务名即可。默认只监听本机，演示密码仅适用于本地虚构数据。

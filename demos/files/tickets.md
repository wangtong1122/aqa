# 回声客服 · 工单处理与客户进度同步

## 版本与范围
v1.1。通过同一页面的客服工作台和客户查询区模拟两方操作。无需登录。状态 open 显示「处理中」，resolved 显示「已解决」。

## 验收标准
- 创建工单后获得独立编号，客服和客户两侧初始状态均为 open，记录一条创建事件。
- 客服点击「标记为已解决」后，客户点击「刷新客户进度」应立即看到已解决。重新打开页面，选择同一编号，结果仍然一致。
- 重复处理已解决工单应保持已解决，只产生一条解决事件。解决 A 工单不得影响同时处于处理中的 B 工单。
- 查询不存在的工单返回 404，不能展示其他工单的处理结果。

## 接口和数据
POST /tickets 使用查询参数 subject，成功返回 201 和 id。GET /tickets 返回客服列表。POST /support/{id}/resolve 处理工单。GET /customer/{id} 查询客户侧 status。
只读库 demo_tickets 的 tickets 表按 id 核对 support_status、customer_status。ticket_events 按 ticket_id 查询 action。仅通过 DELETE /tickets/{id} 清理本次创建的工单，返回 204 并级联清理事件。

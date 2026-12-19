"""仅供 test_demo_projects.py 离线隔离使用的内存接口。"""

from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query


def create_app(*, broken: bool = False) -> FastAPI:
    app = FastAPI(title="AQA 练习项目")
    app.state.broken = broken
    stock = app.state.stock = {}
    tickets = app.state.tickets = {}

    @app.get("/checkout")
    async def checkout(subtotal: int = Query(ge=0), shipping: int = Query(ge=0)):
        # 缺陷版漏掉刚好满 100 元的订单。
        eligible = subtotal > 10000 if app.state.broken else subtotal >= 10000
        discount = 1000 if eligible else 0
        return {"discount": discount, "payable": subtotal + shipping - discount}

    @app.post("/stock", status_code=201)
    async def create_stock():
        sku = uuid4().hex
        stock[sku] = {"remaining": 10, "orders": {}}
        return {"sku": sku}

    @app.post("/stock/{sku}/reserve")
    async def reserve(sku: str, order: str, quantity: int = Query(gt=0)):
        item = stock.get(sku)
        if item is None:
            raise HTTPException(404, "商品不存在")
        orders = item["orders"]
        if order in orders and orders[order] != quantity:
            raise HTTPException(409, "同一订单不能变更数量")
        if app.state.broken or order not in orders:
            if quantity > item["remaining"]:
                raise HTTPException(409, "库存不足")
            item["remaining"] -= quantity
            orders[order] = quantity
        return {"remaining": item["remaining"]}

    @app.delete("/stock/{sku}", status_code=204)
    async def delete_stock(sku: str):
        if stock.pop(sku, None) is None:
            raise HTTPException(404, "商品不存在")

    @app.post("/tickets", status_code=201)
    async def create_ticket():
        ticket = uuid4().hex
        tickets[ticket] = {"support": "open", "customer": "open"}
        return {"id": ticket}

    @app.post("/support/{ticket}/resolve")
    async def resolve(ticket: str):
        if ticket not in tickets:
            raise HTTPException(404, "工单不存在")
        tickets[ticket]["support"] = "resolved"
        if not app.state.broken:
            tickets[ticket]["customer"] = "resolved"
        return {"status": tickets[ticket]["support"]}

    @app.get("/customer/{ticket}")
    async def detail(ticket: str):
        if ticket not in tickets:
            raise HTTPException(404, "工单不存在")
        return {"status": tickets[ticket]["customer"]}

    @app.delete("/tickets/{ticket}", status_code=204)
    async def delete_ticket(ticket: str):
        if tickets.pop(ticket, None) is None:
            raise HTTPException(404, "工单不存在")

    return app

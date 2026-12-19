-- 仅用于本机虚构样本。应用与分析账号分离，每个项目只授权自己的库。
CREATE USER 'shop_ro'@'%' IDENTIFIED BY 'DemoRead_2026';
CREATE USER 'stock_ro'@'%' IDENTIFIED BY 'DemoRead_2026';
CREATE USER 'tickets_ro'@'%' IDENTIFIED BY 'DemoRead_2026';
GRANT SELECT ON demo_shop.* TO 'shop_ro'@'%';
GRANT SELECT ON demo_stock.* TO 'stock_ro'@'%';
GRANT SELECT ON demo_tickets.* TO 'tickets_ro'@'%';

CREATE USER 'shop_app'@'%' IDENTIFIED BY 'ShopLocal_2026';
CREATE USER 'stock_app'@'%' IDENTIFIED BY 'StockLocal_2026';
CREATE USER 'tickets_app'@'%' IDENTIFIED BY 'TicketsLocal_2026';
GRANT SELECT, INSERT, DELETE ON demo_shop.* TO 'shop_app'@'%';
GRANT SELECT, INSERT, UPDATE, DELETE ON demo_stock.* TO 'stock_app'@'%';
GRANT SELECT, INSERT, UPDATE, DELETE ON demo_tickets.* TO 'tickets_app'@'%';

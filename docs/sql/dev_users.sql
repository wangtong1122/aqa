-- 仅限隔离的本地开发库。固定演示密码已公开，禁止在生产或共享环境执行。
-- 先执行本文件，再执行 init_data.sql。不会更改已有账号。
SET NAMES utf8mb4;
START TRANSACTION;

INSERT INTO users (id, username, display_name, role, password_hash, is_active, created_at)
SELECT UUID(), 'admin', '平台管理员', 'admin',
       '$argon2id$v=19$m=65536,t=3,p=4$Yoa9y/AS157DO0SkUWTuQg$4LUv1dlULlTLyXPuvII2Z1aUM3KKt2a96XpGCUtCxk8', 1, UTC_TIMESTAMP(6)
FROM (SELECT 1) AS seed LEFT JOIN users AS u ON u.username = 'admin'
WHERE u.id IS NULL;

INSERT INTO users (id, username, display_name, role, password_hash, is_active, created_at)
SELECT UUID(), 'qa_wang', '王测试', 'qa',
       '$argon2id$v=19$m=65536,t=3,p=4$0eZEO2TiPImMgIz2rDkr/g$iaz241uANucl4iDZtkSt32kc3hVZiqM7pM+XWZwZTLo', 1, UTC_TIMESTAMP(6)
FROM (SELECT 1) AS seed LEFT JOIN users AS u ON u.username = 'qa_wang'
WHERE u.id IS NULL;

COMMIT;

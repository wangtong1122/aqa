-- 仅用于存量项目，先核对同名版本的用途。停写后执行，不覆盖已有基线。
SET NAMES utf8mb4;
START TRANSACTION;

UPDATE versions AS candidate
LEFT JOIN versions AS existing
    ON existing.project_id = candidate.project_id AND existing.is_baseline = 1
SET candidate.is_baseline = 1
WHERE candidate.name = 'develop_基线版本' AND existing.id IS NULL;

INSERT INTO versions (id, project_id, name, description, status, is_baseline, created_at)
SELECT UUID(), p.id, 'develop_基线版本', '在这里查看所有子版本的需求、用例、缺陷和测试结果。',
       'active', 1, UTC_TIMESTAMP(6)
FROM projects AS p
LEFT JOIN versions AS v ON v.project_id = p.id AND v.is_baseline = 1
WHERE v.id IS NULL;

COMMIT;

import { describe, expect, it } from 'vitest';
import { compileTestDsl } from '@aqa/dsl-compiler';
import {
  BudgetExceededError,
  FrozenExpectationViolationError,
  HostNotAllowedError,
  PolicyEngine,
  ReadOnlySqlViolationError,
} from './index';

describe('@aqa/policy-engine', () => {
  const policy = new PolicyEngine();

  describe('assertReadOnlySql', () => {
    it('allows legitimate read-only SELECT, SHOW, EXPLAIN, and WITH CTE queries', () => {
      expect(() =>
        policy.assertReadOnlySql('SELECT id, amount FROM orders WHERE status = "DELETE"')
      ).not.toThrow();
      expect(() =>
        policy.assertReadOnlySql("SELECT * FROM invoices WHERE note = 'DROP TABLE foo; --'")
      ).not.toThrow();
      expect(() => policy.assertReadOnlySql('SHOW TABLES;')).not.toThrow();
      expect(() =>
        policy.assertReadOnlySql('EXPLAIN SELECT COUNT(*) FROM v_ai_profit_summary')
      ).not.toThrow();
      expect(() =>
        policy.assertReadOnlySql(
          'WITH cte AS (SELECT id, revenue FROM v_ai_sales) SELECT SUM(revenue) FROM cte'
        )
      ).not.toThrow();
    });

    it('rejects DML/DDL, stacked semicolons, row locks, and MySQL conditional comment bypasses', () => {
      const dangerousQueries = [
        'INSERT INTO users (name) VALUES ("a")',
        'UPDATE users SET role = "admin"',
        'DELETE FROM orders WHERE id = 1',
        'DROP TABLE users',
        'ALTER TABLE users ADD COLUMN x INT',
        'TRUNCATE TABLE audit_logs',
        'GRANT ALL PRIVILEGES ON *.* TO "u"@"%"',
        'SELECT 1; DROP TABLE users;',
        'SELECT * FROM users /* comment */ ; DELETE FROM users',
        'SELECT 1 /*!50000 ; DELETE FROM users */',
        'SELECT * FROM users INTO OUTFILE "/tmp/dump.txt"',
        'SELECT * FROM accounts WHERE id = 1 FOR UPDATE',
        '   ',
      ];

      for (const sql of dangerousQueries) {
        expect(() => policy.assertReadOnlySql(sql)).toThrow(
          ReadOnlySqlViolationError
        );
      }
    });
  });

  describe('assertAllowedHost & assertBudgetWithinLimit', () => {
    it('enforces host allowlist patterns and rejects unauthorized hosts', () => {
      expect(() =>
        policy.assertAllowedHost('http://127.0.0.1:5174/dashboard', ['127.0.0.1', 'localhost'])
      ).not.toThrow();
      expect(() =>
        policy.assertAllowedHost('https://api.staging.finops.internal/v1', ['*.finops.internal'])
      ).not.toThrow();
      expect(() =>
        policy.assertAllowedHost('https://evil.attacker.com/exfil', ['127.0.0.1', '*.finops.internal'])
      ).toThrow(HostNotAllowedError);
    });

    it('rejects usage exceeding configured budgets', () => {
      expect(() =>
        policy.assertBudgetWithinLimit(
          { durationMs: 5000, steps: 10, requests: 20, tokens: 500 },
          { maxDurationMs: 10000, maxSteps: 50, maxRequests: 100, maxTokens: 1000 }
        )
      ).not.toThrow();

      expect(() =>
        policy.assertBudgetWithinLimit(
          { durationMs: 12000, steps: 10 },
          { maxDurationMs: 10000 }
        )
      ).toThrow(BudgetExceededError);
    });
  });

  describe('assertFrozenExpectations', () => {
    it('passes for intact compiled assertions and throws FrozenExpectationViolationError on tampering', () => {
      const plan = compileTestDsl({
        id: 'tc_frozen_policy',
        name: 'Frozen expectation policy check',
        priority: 'P0',
        steps: [
          {
            id: 's1',
            action: 'api.get',
            params: { path: '/api/v1/health' },
            saveAs: 'resp',
          },
        ],
        assertions: [
          {
            id: 'a1',
            type: 'equals',
            layer: 'API',
            priority: 'P0',
            target: '${resp.statusCode}',
            expected: 200,
            hardFail: true,
          },
        ],
      });

      const intact = policy.assertFrozenExpectations(plan, plan.assertions);
      expect(intact.valid).toBe(true);

      // Tamper by weakening expected status or removing hardFail
      const weakened = plan.assertions.map((a) => ({
        ...a,
        hardFail: false,
      }));
      expect(() => policy.assertFrozenExpectations(plan, weakened)).toThrow(
        FrozenExpectationViolationError
      );
    });
  });
});

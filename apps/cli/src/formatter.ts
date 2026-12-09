import chalk from 'chalk';
import Table from 'cli-table3';

/**
 * Renders a prominent colored section header for CLI command output.
 *
 * @param title - Primary heading shown in bold cyan
 * @param subtitle - Optional secondary context line (project slug, run ID, file path)
 */
export function printHeader(title: string, subtitle?: string): void {
  console.log('');
  console.log(chalk.bold.cyan(`=== ${title} ===`));
  if (subtitle) {
    console.log(chalk.gray(subtitle));
  }
}

/**
 * Renders a two-column Metric/Value key-value summary table in the terminal.
 */
export function printKeyValueTable(rows: Array<[string, string | number]>): void {
  const table = new Table({
    head: [chalk.bold('Metric'), chalk.bold('Value')],
    style: { head: ['cyan'], border: ['gray'] },
  });
  for (const [k, v] of rows) {
    table.push([k, String(v)]);
  }
  console.log(table.toString());
}

/**
 * Renders an arbitrary multi-column bordered table (used for defects, status,
 * active projects, and per-category benchmark breakdowns).
 */
export function printDataTable(
  headers: string[],
  rows: Array<Array<string | number>>
): void {
  const table = new Table({
    head: headers.map((h) => chalk.bold(h)),
    style: { head: ['cyan'], border: ['gray'] },
  });
  for (const row of rows) {
    table.push(row.map((cell) => String(cell)));
  }
  console.log(table.toString());
}

/**
 * Formats an AQA verdict or service health state with semantic ANSI colors.
 * Green = healthy/passed, Yellow = warning/inconclusive, Red = blocked/failed/down.
 */
export function formatVerdictBadge(verdict: string): string {
  switch (verdict.toUpperCase()) {
    case 'ALLOW':
    case 'PASS':
    case 'PASSED':
    case 'COMPLETED':
    case 'UP':
    case 'FIXED':
      return chalk.bold.green(verdict);
    case 'WARN':
    case 'INCONCLUSIVE':
    case 'FLAKY':
    case 'PARTIAL':
    case 'CONFIRMED':
    case 'IN_PROGRESS':
    case 'MEDIUM':
      return chalk.bold.yellow(verdict);
    case 'BLOCK':
    case 'FAIL':
    case 'FAILED':
    case 'BLOCKED':
    case 'INFRA_ERROR':
    case 'ERROR':
    case 'DOWN':
    case 'CRITICAL':
    case 'HIGH':
      return chalk.bold.red(verdict);
    default:
      return chalk.bold.white(verdict);
  }
}

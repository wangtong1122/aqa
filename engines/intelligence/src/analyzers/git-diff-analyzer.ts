import { execFileSync } from 'node:child_process';
import * as fs from 'node:fs';
import * as path from 'node:path';

/**
 * Runs read-only `git diff --name-only` and `git status --porcelain` inside `repoPath`
 * and returns a deduplicated, sorted list of changed repository-relative file paths.
 *
 * By default filters out `qaq/` so autonomous QA platform artifacts never pollute
 * change-impact scoring when analyzing a host repository.
 */
export function getGitChangedFiles(
  repoPath: string,
  baseRef?: string,
  excludePrefixes: string[] = ['qaq/'],
): string[] {
  const resolved = path.resolve(repoPath);
  if (!fs.existsSync(resolved)) {
    return [];
  }

  const changed = new Set<string>();

  // Execute git read-only subcommands with a bounded 5s timeout to prevent hangs on broken repos
  const runGit = (args: string[]): string => {
    try {
      return execFileSync('git', ['-C', resolved, ...args], {
        encoding: 'utf8',
        timeout: 5000,
        stdio: ['ignore', 'pipe', 'ignore'],
      });
    } catch {
      return '';
    }
  };

  if (baseRef && baseRef.trim()) {
    const out = runGit(['diff', '--name-only', baseRef.trim()]);
    for (const line of out.split(/\r?\n/)) {
      const p = line.trim();
      if (p) changed.add(p);
    }
  } else {
    // Working tree diff against HEAD
    const diffOut = runGit(['diff', '--name-only', 'HEAD']);
    for (const line of diffOut.split(/\r?\n/)) {
      const p = line.trim();
      if (p) changed.add(p);
    }
  }

  // Also include staged/unstaged changes from porcelain status (read-only)
  const statusOut = runGit(['status', '--porcelain']);
  for (const line of statusOut.split(/\r?\n/)) {
    if (line.length < 4) continue;
    const rawPath = line.slice(3).trim();
    const filePath = rawPath.includes(' -> ') ? rawPath.split(' -> ').pop()!.trim() : rawPath;
    if (filePath) changed.add(filePath);
  }

  return Array.from(changed)
    .filter((p) => !excludePrefixes.some((prefix) => p.startsWith(prefix)))
    .sort();
}

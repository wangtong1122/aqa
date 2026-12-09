/**
 * @module @aqa/engine-intelligence/analyzers/file-scanner
 *
 * Read-only recursive repository walker for {@link ProjectIntelligenceEngine}.
 * Enforces deterministic alphabetical ordering, a 2 MB per-file safety cap,
 * default exclusion of build/dependency/QA-platform directories, and fast
 * 512-byte header probing for OpenAPI / Swagger specs.
 */
import * as fs from 'node:fs';
import * as path from 'node:path';

/**
 * Directory names excluded by default during repository scanning so third-party
 * dependencies, build outputs, IDE caches, and the `qaq/` platform itself are never
 * mistakenly ingested into the target application's Knowledge Graph.
 */
export const DEFAULT_EXCLUDED_DIRS = new Set([
  'node_modules',
  '.git',
  'dist',
  'target',
  'qaq',
  '.codegraph',
  '.turbo',
  '.runtime',
  '.cache',
  'coverage',
  'build',
  '.next',
  '.nuxt',
  '.idea',
  '.vscode',
  'logs',
  'patches',
  '.artifacts',
  'vendor',
  '__pycache__',
]);

/** Supported source/specification artifact categories recognized by the static analyzers. */
export type ScannedFileCategory =
  | 'typescript'
  | 'vue'
  | 'java'
  | 'sql'
  | 'prisma'
  | 'markdown'
  | 'openapi';

/** Metadata descriptor for a single repository file eligible for static analysis. */
export interface ScannedFile {
  absPath: string;
  relPath: string;
  category: ScannedFileCategory;
  sizeBytes: number;
}

/** Upper size bound (2 MB) preventing huge generated dumps or SQL seed files from stalling scans. */
const MAX_TEXT_FILE_BYTES = 2 * 1024 * 1024;

/** Checks whether a directory/file entry matches default or user-supplied exclusion rules. */
function shouldExcludeSegment(name: string, relPath: string, extraExcludes: Set<string>): boolean {
  if (DEFAULT_EXCLUDED_DIRS.has(name) || extraExcludes.has(name)) {
    return true;
  }
  const relNorm = relPath.replace(/\\/g, '/');
  for (const ex of extraExcludes) {
    if (!ex) continue;
    const normEx = ex.replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
    if (!normEx) continue;
    if (relNorm === normEx || relNorm.startsWith(`${normEx}/`)) {
      return true;
    }
  }
  return false;
}

/**
 * Classifies a file by extension and lightweight 512-byte OpenAPI header sniffing,
 * skipping unit tests and `.d.ts` ambient type declarations.
 */
function classifyFile(absPath: string, relPath: string, sizeBytes: number): ScannedFileCategory | null {
  const lower = relPath.toLowerCase();

  // Skip test/spec/declaration files from production topology extraction
  if (
    lower.endsWith('.d.ts') ||
    lower.endsWith('.test.ts') ||
    lower.endsWith('.spec.ts') ||
    lower.endsWith('test.java')
  ) {
    return null;
  }

  if (lower.endsWith('.prisma')) return 'prisma';
  if (lower.endsWith('.vue')) return 'vue';
  if (lower.endsWith('.java')) return 'java';
  if (lower.endsWith('.sql')) return 'sql';
  if (lower.endsWith('.md')) return 'markdown';
  if (lower.endsWith('.ts') || lower.endsWith('.tsx')) return 'typescript';

  // Detect OpenAPI / Swagger specs by filename or header probe
  if (
    (lower.endsWith('.yaml') || lower.endsWith('.yml') || lower.endsWith('.json')) &&
    sizeBytes < 1024 * 1024 &&
    (lower.includes('openapi') || lower.includes('swagger') || lower.includes('api-spec'))
  ) {
    try {
      const fd = fs.openSync(absPath, 'r');
      const buf = Buffer.alloc(512);
      const bytesRead = fs.readSync(fd, buf, 0, 512, 0);
      fs.closeSync(fd);
      const head = buf.toString('utf8', 0, bytesRead);
      if (/\b(openapi|swagger)\s*["']?\s*:/i.test(head)) {
        return 'openapi';
      }
    } catch {
      return null;
    }
  }

  return null;
}

/**
 * Recursively walks `repoPath` (read-only) and returns a deterministically sorted list
 * of analyzable source and specification files, merging any explicit `docPaths`.
 */
export function scanRepositoryFiles(
  repoPath: string,
  excludePaths: string[] = [],
  docPaths: string[] = [],
): ScannedFile[] {
  const root = path.resolve(repoPath);
  if (!fs.existsSync(root)) {
    return [];
  }

  const extraExcludes = new Set(
    excludePaths.map((p) => p.replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')).filter(Boolean),
  );
  const files: ScannedFile[] = [];
  const seenAbs = new Set<string>();

  const walk = (dir: string): void => {
    let entries: fs.Dirent[];
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }

    for (const entry of entries) {
      const absPath = path.join(dir, entry.name);
      const relPath = path.relative(root, absPath).replace(/\\/g, '/');

      if (shouldExcludeSegment(entry.name, relPath, extraExcludes)) {
        continue;
      }

      if (entry.isDirectory()) {
        walk(absPath);
      } else if (entry.isFile()) {
        let stat: fs.Stats;
        try {
          stat = fs.statSync(absPath);
        } catch {
          continue;
        }
        if (stat.size > MAX_TEXT_FILE_BYTES) continue;
        const category = classifyFile(absPath, relPath, stat.size);
        if (category && !seenAbs.has(absPath)) {
          seenAbs.add(absPath);
          files.push({
            absPath,
            relPath,
            category,
            sizeBytes: stat.size,
          });
        }
      }
    }
  };

  walk(root);

  // Also scan explicit docPaths if they point outside default walked paths
  for (const docPath of docPaths) {
    const resolvedDoc = path.isAbsolute(docPath) ? docPath : path.resolve(root, docPath);
    if (!fs.existsSync(resolvedDoc)) continue;
    const stat = fs.statSync(resolvedDoc);
    if (stat.isFile() && resolvedDoc.toLowerCase().endsWith('.md') && !seenAbs.has(resolvedDoc)) {
      seenAbs.add(resolvedDoc);
      files.push({
        absPath: resolvedDoc,
        relPath: path.relative(root, resolvedDoc).replace(/\\/g, '/'),
        category: 'markdown',
        sizeBytes: stat.size,
      });
    } else if (stat.isDirectory()) {
      walk(resolvedDoc);
    }
  }

  files.sort((a, b) => a.relPath.localeCompare(b.relPath));
  return files;
}

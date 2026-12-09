/**
 * @module @aqa/evidence-sdk
 *
 * Canonical evidence persistence, secret redaction, and structured database
 * diffing SDK for the Autonomous QA Platform.
 *
 * Key architectural guarantees:
 * 1. **Canonical storage path**: Regardless of `process.cwd()` or legacy
 *    `.aqa-evidence` environment defaults, artifacts always resolve cleanly
 *    under `<qaqRoot>/.artifacts/evidences` unless explicitly overridden.
 * 2. **Zero-secret leakage**: Every JSON artifact and API trace passes through
 *    recursive secret redaction (Authorization, Cookie, JWTs, passwords,
 *    session tokens) BEFORE touching disk or PostgreSQL.
 * 3. **Content integrity**: Every persisted file records its SHA-256 digest
 *    and exact byte length for tamper-evident audit chains.
 */
import { createHash, randomUUID } from 'node:crypto';
import fsSync from 'node:fs';
import fs from 'node:fs/promises';
import path from 'node:path';
import { prisma, type Evidence, type Prisma, type PrismaClient } from '@aqa/database';
import type {
  ApiTraceRecord,
  DbDiffRecord,
  EvidenceCollector,
  EvidenceItem,
  EvidenceKind,
} from '@aqa/runner-sdk';

/**
 * Walks upward from the compiled module directory to locate the canonical
 * `qaq/` monorepo root (identified by co-located `packages/evidence-sdk` and
 * `engines` directories). This prevents accidentally ascending to the parent
 * repository root or creating stray folders relative to `process.cwd()`.
 */
function locateQaqRootDir(startDir: string = __dirname): string {
  let cursor = path.resolve(startDir);
  for (let depth = 0; depth < 8; depth += 1) {
    const hasEvidencePkg = fsSync.existsSync(
      path.join(cursor, 'packages', 'evidence-sdk')
    );
    const hasEnginesDir = fsSync.existsSync(path.join(cursor, 'engines'));
    if (hasEvidencePkg && hasEnginesDir) {
      return cursor;
    }
    const parent = path.dirname(cursor);
    if (parent === cursor) break;
    cursor = parent;
  }
  // Deterministic fallback: `packages/evidence-sdk/{src,dist}` sits 3 levels beneath `qaq/`.
  return path.resolve(startDir, '../../..');
}

/**
 * Absolute path to the `qaq/` workspace root resolved from module location,
 * independent of `process.cwd()`.
 */
export const QAQ_ROOT_DIR = locateQaqRootDir(__dirname);

/**
 * Legacy directory name retired in favor of `<qaqRoot>/.artifacts/evidences`.
 * Any `AQA_EVIDENCE_DIR` value pointing at `.aqa-evidence` is redirected to
 * the canonical artifacts folder so stray directories are never created.
 */
const LEGACY_EVIDENCE_DIR_PATTERN = /(?:^|[\\/])\.aqa-evidence[\\/]?$/i;

/**
 * Resolves the canonical evidence storage directory independent of `process.cwd()`.
 *
 * Resolution rules:
 * - Empty/unset env value -> `<qaqRoot>/.artifacts/evidences`
 * - Legacy `.aqa-evidence` env value -> normalized to `<qaqRoot>/.artifacts/evidences`
 * - Custom absolute path -> preserved as-is
 * - Custom relative path -> resolved relative to `QAQ_ROOT_DIR` (never `cwd`)
 *
 * @param envOverride Optional override string (defaults to `process.env.AQA_EVIDENCE_DIR`).
 * @returns Absolute canonical filesystem directory for evidence artifacts.
 */
export function resolveCanonicalEvidenceBaseDir(
  envOverride: string | undefined = process.env.AQA_EVIDENCE_DIR
): string {
  const canonicalDefault = path.join(QAQ_ROOT_DIR, '.artifacts', 'evidences');
  const trimmed = envOverride?.trim();
  if (!trimmed || LEGACY_EVIDENCE_DIR_PATTERN.test(trimmed)) {
    return canonicalDefault;
  }
  return path.isAbsolute(trimmed)
    ? path.resolve(trimmed)
    : path.resolve(QAQ_ROOT_DIR, trimmed);
}

/**
 * Canonical default base directory where `EvidenceStore` persists artifacts:
 * `<qaqRoot>/.artifacts/evidences`.
 */
export const DEFAULT_EVIDENCE_BASE_DIR = resolveCanonicalEvidenceBaseDir();

/**
 * Object key regexes whose values must always be scrubbed before persistence
 * so credentials, session tokens, and API keys never land on disk or in DB logs.
 */
const SENSITIVE_KEY_PATTERNS: RegExp[] = [
  /authorization/i,
  /^cookie$/i,
  /^set-cookie$/i,
  /password/i,
  /passwd/i,
  /secret/i,
  /token/i,
  /api[-_]?key/i,
  /access[-_]?key/i,
  /private[-_]?key/i,
  /credential/i,
  /x-auth/i,
  /session[-_]?id/i,
  /finops_session/i,
  /jwt/i,
];

/** Matches inline `Bearer <token>` or `Basic <base64>` credentials inside free-form strings. */
const INLINE_BEARER_REGEX = /\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}/gi;
/** Matches compact three-segment JWS/JWT tokens embedded in text or log fields. */
const INLINE_JWT_REGEX = /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b/g;

/**
 * Redacts cookie values while preserving cookie names and standard transport
 * attributes (`Path`, `HttpOnly`, `SameSite`, etc.) for debugging diagnostics.
 */
function redactCookieHeaderValue(raw: string): string {
  return raw
    .split(';')
    .map((segment) => {
      const trimmed = segment.trim();
      const eqIdx = trimmed.indexOf('=');
      if (eqIdx <= 0) return trimmed;
      const name = trimmed.slice(0, eqIdx).trim();
      // Keep non-secret cookie attributes like Path, HttpOnly, SameSite, Max-Age, Domain, Expires
      if (
        /^(path|domain|expires|max-age|samesite|secure|httponly|priority)$/i.test(
          name
        )
      ) {
        return trimmed;
      }
      return `${name}=[REDACTED]`;
    })
    .join('; ');
}

/**
 * Preserves the HTTP authentication scheme (`Bearer`, `Basic`) while replacing
 * the credential payload with `[REDACTED]`.
 */
function redactAuthHeaderValue(raw: string): string {
  const spaceIdx = raw.indexOf(' ');
  if (spaceIdx > 0) {
    const scheme = raw.slice(0, spaceIdx);
    return `${scheme} [REDACTED]`;
  }
  return '[REDACTED]';
}

/**
 * Scrubs inline Bearer/Basic headers, compact JWTs, and caller-supplied custom
 * regex patterns from arbitrary string payloads.
 */
function redactStringSecrets(
  value: string,
  extraRegexes: readonly RegExp[]
): string {
  let out = value
    .replace(INLINE_BEARER_REGEX, (_match, scheme: string) => `${scheme} [REDACTED]`)
    .replace(INLINE_JWT_REGEX, '[REDACTED_JWT]');
  for (const re of extraRegexes) {
    out = out.replace(re, '[REDACTED]');
  }
  return out;
}

/**
 * Deeply clones and redacts sensitive headers, cookies, credentials, passwords,
 * and inline JWT tokens from an arbitrary JSON-like structure.
 *
 * Uses a `WeakMap` cycle guard so self-referential runtime objects never cause
 * infinite recursion when serializing diagnostic traces.
 *
 * @param obj Arbitrary object, array, or primitive to sanitize.
 * @param extraPatterns Optional list of additional regex patterns to redact.
 * @returns Sanitized deep clone with the same TypeScript shape.
 */
export function redactHeadersAndSecrets<T>(
  obj: T,
  extraPatterns: readonly string[] = []
): T {
  const extraRegexes: RegExp[] = [];
  for (const pat of extraPatterns) {
    try {
      extraRegexes.push(new RegExp(pat, 'gi'));
    } catch {
      // Ignore malformed user-supplied regex patterns rather than breaking evidence capture
    }
  }

  // Track visited object references to preserve structure safely on cyclic graphs
  const seen = new WeakMap<object, unknown>();

  const walk = (value: unknown, parentKey?: string): unknown => {
    if (value === null || value === undefined) {
      return value;
    }

    if (typeof value === 'string') {
      if (parentKey) {
        if (/^authorization$/i.test(parentKey)) {
          return redactAuthHeaderValue(value);
        }
        if (/^(cookie|set-cookie)$/i.test(parentKey)) {
          return redactCookieHeaderValue(value);
        }
        if (SENSITIVE_KEY_PATTERNS.some((re) => re.test(parentKey))) {
          return '[REDACTED]';
        }
      }
      return redactStringSecrets(value, extraRegexes);
    }

    if (typeof value !== 'object') {
      if (
        parentKey &&
        SENSITIVE_KEY_PATTERNS.some((re) => re.test(parentKey))
      ) {
        return '[REDACTED]';
      }
      return value;
    }

    // Leave binary buffers and Date instances untouched
    if (Buffer.isBuffer(value) || value instanceof Date) {
      return value;
    }

    if (seen.has(value)) {
      return seen.get(value);
    }

    if (Array.isArray(value)) {
      const arr: unknown[] = [];
      seen.set(value, arr);
      for (const item of value) {
        arr.push(walk(item, parentKey));
      }
      return arr;
    }

    const record = value as Record<string, unknown>;
    const clone: Record<string, unknown> = {};
    seen.set(value, clone);
    for (const [k, v] of Object.entries(record)) {
      clone[k] = walk(v, k);
    }
    return clone;
  };

  return walk(obj) as T;
}

/**
 * Field-level diff record describing a single database row whose values
 * mutated between a before-snapshot and an after-snapshot.
 */
export interface DbRowChange {
  /** Primary key or canonical serialized row identifier. */
  key: string;
  /** Row state captured prior to the operation. */
  before: Record<string, unknown>;
  /** Row state captured after the operation. */
  after: Record<string, unknown>;
  /** Map of mutated column names to their `{ before, after }` values. */
  changedFields: Record<string, { before: unknown; after: unknown }>;
}

/**
 * Structured comparison summary between two read-only database snapshots.
 */
export interface DbRowsDiff {
  /** Column used to correlate rows, or `null` when falling back to full-row canonical JSON. */
  keyField: string | null;
  /** Total rows present before the tested action. */
  beforeCount: number;
  /** Total rows present after the tested action. */
  afterCount: number;
  /** Newly inserted rows present only in `afterRows`. */
  added: Record<string, unknown>[];
  /** Deleted rows present only in `beforeRows`. */
  removed: Record<string, unknown>[];
  /** Rows present in both snapshots with at least one modified column. */
  changed: DbRowChange[];
  /** Count of rows identical across both snapshots. */
  unchangedCount: number;
  /** Human-readable single-line diff summary for logs and UI badges. */
  summary: string;
}

/**
 * Builds a deterministic map key for a database row using either the chosen
 * primary key column or a key-sorted JSON tuple fallback.
 */
function stableRowKey(row: Record<string, unknown>, keyField: string | null): string {
  if (keyField && Object.prototype.hasOwnProperty.call(row, keyField)) {
    return String(row[keyField]);
  }
  const keys = Object.keys(row).sort();
  return JSON.stringify(keys.map((k) => [k, row[k]]));
}

/**
 * Automatically selects a common identifier column (`id`, `uuid`, `code`, `key`, `pk`)
 * if every row in both snapshots populates it.
 */
function detectKeyField(
  beforeRows: readonly Record<string, unknown>[],
  afterRows: readonly Record<string, unknown>[]
): string | null {
  const sample = beforeRows[0] ?? afterRows[0];
  if (!sample) return null;
  const preferred = ['id', 'uuid', 'code', 'key', 'pk'];
  for (const candidate of preferred) {
    if (
      Object.prototype.hasOwnProperty.call(sample, candidate) &&
      beforeRows.every((r) => r[candidate] !== undefined) &&
      afterRows.every((r) => r[candidate] !== undefined)
    ) {
      return candidate;
    }
  }
  return null;
}

/**
 * Computes a deterministic structural diff (added, removed, changed, unchanged)
 * between two sets of database rows captured before and after a test step.
 *
 * @param beforeRows Rows observed prior to the action.
 * @param afterRows Rows observed after the action.
 * @param keyField Optional explicit primary key column name.
 * @returns Structured `DbRowsDiff` suitable for `DB_DIFF` evidence artifacts.
 */
export function computeDbDiff(
  beforeRows: readonly Record<string, unknown>[],
  afterRows: readonly Record<string, unknown>[],
  keyField?: string
): DbRowsDiff {
  const effectiveKey = keyField ?? detectKeyField(beforeRows, afterRows);
  const beforeMap = new Map<string, Record<string, unknown>>();
  const afterMap = new Map<string, Record<string, unknown>>();

  // Disambiguate duplicate keys with positional suffixes so duplicate-row bugs remain visible
  beforeRows.forEach((row, idx) => {
    const k = stableRowKey(row, effectiveKey);
    const uniqueKey = beforeMap.has(k) ? `${k}#${idx}` : k;
    beforeMap.set(uniqueKey, row);
  });

  afterRows.forEach((row, idx) => {
    const k = stableRowKey(row, effectiveKey);
    const uniqueKey = afterMap.has(k) ? `${k}#${idx}` : k;
    afterMap.set(uniqueKey, row);
  });

  const added: Record<string, unknown>[] = [];
  const removed: Record<string, unknown>[] = [];
  const changed: DbRowChange[] = [];
  let unchangedCount = 0;

  for (const [k, afterRow] of afterMap.entries()) {
    const beforeRow = beforeMap.get(k);
    if (!beforeRow) {
      added.push(afterRow);
      continue;
    }
    const allFields = new Set([
      ...Object.keys(beforeRow),
      ...Object.keys(afterRow),
    ]);
    const changedFields: Record<string, { before: unknown; after: unknown }> = {};
    for (const field of allFields) {
      const bVal = beforeRow[field];
      const aVal = afterRow[field];
      if (JSON.stringify(bVal) !== JSON.stringify(aVal)) {
        changedFields[field] = { before: bVal, after: aVal };
      }
    }
    if (Object.keys(changedFields).length > 0) {
      changed.push({
        key: k,
        before: beforeRow,
        after: afterRow,
        changedFields,
      });
    } else {
      unchangedCount += 1;
    }
  }

  for (const [k, beforeRow] of beforeMap.entries()) {
    if (!afterMap.has(k)) {
      removed.push(beforeRow);
    }
  }

  const summary = `DB diff: +${added.length} added, -${removed.length} removed, ~${changed.length} changed, ${unchangedCount} unchanged`;

  return {
    keyField: effectiveKey,
    beforeCount: beforeRows.length,
    afterCount: afterRows.length,
    added,
    removed,
    changed,
    unchangedCount,
    summary,
  };
}

/**
 * Input contract for persisting an artifact file and its database metadata row.
 */
export interface SaveArtifactInput {
  /** Owning project identifier. */
  projectId: string;
  /** Optional parent test run ID (used to group files into run subdirectories). */
  testRunId?: string | null;
  /** Optional parent test execution ID. */
  testExecutionId?: string | null;
  /** Optional parent step execution ID. */
  stepExecutionId?: string | null;
  /** Optional linked defect ID for evidence-chain traceability. */
  defectId?: string | null;
  /** Legacy alias for `kind`. */
  type?: string;
  /** Canonical evidence kind (`SCREENSHOT`, `API_TRACE`, `DB_DIFF`, `SERVER_LOG`, etc.). */
  kind?: string;
  /** Suggested filename (basename sanitized and prefixed with timestamp + UUID). */
  filename: string;
  /** Binary buffer, UTF-8 string, or structured JSON object to persist. */
  content: Buffer | string | Record<string, unknown>;
  /** Explicit MIME type; inferred from file extension when omitted. */
  mimeType?: string;
  /** Short human-readable summary shown in Console Web evidence viewers. */
  summary?: string;
  /** Optional structured metadata persisted alongside the artifact. */
  metadata?: Record<string, unknown>;
  /** Enables automatic secret redaction for JSON payloads (defaults to `true`). */
  redactSecrets?: boolean;
}

/** Alias of the Prisma `Evidence` model returned by `EvidenceStore`. */
export type EvidenceRecord = Evidence;

/**
 * Configuration options for constructing an `EvidenceStore`.
 */
export interface EvidenceStoreOptions {
  /** Override base directory for disk artifacts; defaults to `<qaqRoot>/.artifacts/evidences`. */
  baseDir?: string;
  /** Optional custom PrismaClient instance for dependency injection in tests. */
  prismaClient?: PrismaClient;
  /** When `false`, skips PostgreSQL inserts and stores records only on disk + in-memory index. */
  persistToDb?: boolean;
}

/**
 * Infers a standard MIME type from the artifact filename extension when the
 * caller does not supply an explicit `mimeType`.
 */
function inferMimeType(filename: string, explicit?: string): string {
  if (explicit) return explicit;
  const ext = path.extname(filename).toLowerCase();
  switch (ext) {
    case '.png':
      return 'image/png';
    case '.jpg':
    case '.jpeg':
      return 'image/jpeg';
    case '.webp':
      return 'image/webp';
    case '.webm':
      return 'video/webm';
    case '.mp4':
      return 'video/mp4';
    case '.json':
    case '.har':
      return 'application/json';
    case '.zip':
      return 'application/zip';
    case '.html':
      return 'text/html; charset=utf-8';
    case '.yaml':
    case '.yml':
      return 'application/yaml';
    case '.txt':
    case '.log':
      return 'text/plain; charset=utf-8';
    default:
      return 'application/octet-stream';
  }
}

/**
 * Strips path traversal sequences (`..`) and unsafe filesystem characters from
 * directory/file path segments before constructing on-disk artifact paths.
 */
function sanitizeSegment(raw: string): string {
  return raw.replace(/[^a-zA-Z0-9._-]/g, '_').replace(/\.{2,}/g, '_');
}

/**
 * Dual-layer (filesystem + PostgreSQL) evidence artifact repository.
 *
 * Writes redacted binary/JSON artifacts into run-scoped directories beneath
 * `<qaqRoot>/.artifacts/evidences`, hashes every artifact with SHA-256, and
 * records an indexed `Evidence` row in Prisma with graceful offline fallback.
 */
export class EvidenceStore {
  /** Absolute root directory containing all run-scoped artifact subdirectories. */
  public readonly baseDir: string;
  private readonly db: PrismaClient;
  private readonly persistToDb: boolean;
  private readonly localIndex = new Map<string, EvidenceRecord>();

  constructor(options: EvidenceStoreOptions = {}) {
    // Always resolve explicitly provided paths, or fall back to canonical `<qaqRoot>/.artifacts/evidences`
    this.baseDir = options.baseDir
      ? path.resolve(options.baseDir)
      : resolveCanonicalEvidenceBaseDir();
    this.db = options.prismaClient ?? prisma;
    this.persistToDb = options.persistToDb ?? true;
  }

  /** Static shortcut to `redactHeadersAndSecrets`. */
  static redactHeadersAndSecrets<T>(
    obj: T,
    extraPatterns?: readonly string[]
  ): T {
    return redactHeadersAndSecrets(obj, extraPatterns);
  }

  /** Static shortcut to `computeDbDiff`. */
  static computeDbDiff(
    beforeRows: readonly Record<string, unknown>[],
    afterRows: readonly Record<string, unknown>[],
    keyField?: string
  ): DbRowsDiff {
    return computeDbDiff(beforeRows, afterRows, keyField);
  }

  /** Instance shortcut to `redactHeadersAndSecrets`. */
  redactHeadersAndSecrets<T>(obj: T, extraPatterns?: readonly string[]): T {
    return redactHeadersAndSecrets(obj, extraPatterns);
  }

  /** Instance shortcut to `computeDbDiff`. */
  computeDbDiff(
    beforeRows: readonly Record<string, unknown>[],
    afterRows: readonly Record<string, unknown>[],
    keyField?: string
  ): DbRowsDiff {
    return computeDbDiff(beforeRows, afterRows, keyField);
  }

  /**
   * Persists an artifact to disk (with automatic secret redaction for JSON
   * payloads), computes its SHA-256 checksum, and writes the corresponding
   * `Evidence` record to PostgreSQL when database persistence is enabled.
   */
  async saveArtifact(input: SaveArtifactInput): Promise<EvidenceRecord> {
    const runFolder = sanitizeSegment(input.testRunId ?? 'unassigned');
    const safeFilename = `${Date.now()}_${randomUUID().slice(0, 8)}_${sanitizeSegment(
      path.basename(input.filename)
    )}`;
    const targetDir = path.join(this.baseDir, runFolder);
    await fs.mkdir(targetDir, { recursive: true });
    const filePath = path.join(targetDir, safeFilename);

    let buffer: Buffer;
    let parsedContentJson: Prisma.InputJsonValue | undefined;

    if (Buffer.isBuffer(input.content)) {
      // Binary payloads (PNG screenshots, Playwright trace ZIPs) are written verbatim
      buffer = input.content;
    } else if (typeof input.content === 'string') {
      // Parse and scrub JSON strings before writing so raw tokens never touch disk
      const processed =
        input.redactSecrets !== false &&
        (input.mimeType?.includes('json') || input.filename.endsWith('.json'))
          ? (() => {
              try {
                const parsed = JSON.parse(input.content) as unknown;
                const redacted = redactHeadersAndSecrets(parsed);
                parsedContentJson = redacted as Prisma.InputJsonValue;
                return JSON.stringify(redacted, null, 2);
              } catch {
                return input.content;
              }
            })()
          : input.content;
      buffer = Buffer.from(processed, 'utf8');
    } else {
      const redacted =
        input.redactSecrets !== false
          ? redactHeadersAndSecrets(input.content)
          : input.content;
      parsedContentJson = redacted as Prisma.InputJsonValue;
      buffer = Buffer.from(JSON.stringify(redacted, null, 2), 'utf8');
    }

    await fs.writeFile(filePath, buffer);

    // Compute tamper-evident SHA-256 digest over the exact persisted bytes
    const sha256 = createHash('sha256').update(buffer).digest('hex');
    const sizeBytes = buffer.byteLength;
    const mimeType = inferMimeType(input.filename, input.mimeType);
    const kind = input.kind ?? input.type ?? 'CUSTOM';
    const contentJson: Prisma.InputJsonValue | undefined =
      input.metadata !== undefined
        ? (redactHeadersAndSecrets({
            ...(parsedContentJson && typeof parsedContentJson === 'object'
              ? { data: parsedContentJson }
              : {}),
            metadata: input.metadata,
          }) as Prisma.InputJsonValue)
        : parsedContentJson;

    if (this.persistToDb) {
      try {
        const created = await this.db.evidence.create({
          data: {
            projectId: input.projectId,
            testRunId: input.testRunId ?? null,
            testExecutionId: input.testExecutionId ?? null,
            stepExecutionId: input.stepExecutionId ?? null,
            defectId: input.defectId ?? null,
            kind,
            uri: filePath,
            mimeType,
            sha256,
            sizeBytes,
            summary: input.summary ?? input.filename,
            contentJson,
          },
        });
        this.localIndex.set(created.id, created);
        return created;
      } catch {
        // Fall through to local record when DB is unavailable or FK is synthetic in offline tests
      }
    }

    const localRecord: EvidenceRecord = {
      id: `ev_${randomUUID().replace(/-/g, '').slice(0, 20)}`,
      projectId: input.projectId,
      testRunId: input.testRunId ?? null,
      testExecutionId: input.testExecutionId ?? null,
      stepExecutionId: input.stepExecutionId ?? null,
      defectId: input.defectId ?? null,
      kind,
      uri: filePath,
      mimeType,
      sha256,
      sizeBytes,
      summary: input.summary ?? input.filename,
      contentJson: (contentJson ?? null) as Prisma.JsonValue,
      createdAt: new Date(),
    };
    this.localIndex.set(localRecord.id, localRecord);
    return localRecord;
  }

  /**
   * Resolves the absolute on-disk path for a previously stored evidence record,
   * checking the in-memory index before querying PostgreSQL.
   */
  async getEvidenceFilePath(evidenceId: string): Promise<string | null> {
    const cached = this.localIndex.get(evidenceId);
    if (cached?.uri) {
      return path.resolve(cached.uri);
    }

    if (this.persistToDb) {
      try {
        const row = await this.db.evidence.findUnique({
          where: { id: evidenceId },
          select: { uri: true },
        });
        if (row?.uri) {
          return path.resolve(row.uri);
        }
      } catch {
        return null;
      }
    }

    return null;
  }

  /**
   * Reads the raw bytes and MIME type of an evidence artifact from disk for
   * streaming over HTTP (`/api/v1/evidences/:id/file`) or report bundling.
   */
  async readArtifact(
    evidenceId: string
  ): Promise<{ buffer: Buffer; mimeType: string; filePath: string } | null> {
    const filePath = await this.getEvidenceFilePath(evidenceId);
    if (!filePath) return null;
    try {
      const buffer = await fs.readFile(filePath);
      const cached = this.localIndex.get(evidenceId);
      const mimeType =
        cached?.mimeType ?? inferMimeType(path.basename(filePath));
      return { buffer, mimeType, filePath };
    } catch {
      return null;
    }
  }
}

/**
 * `EvidenceCollector` implementation wired directly into `ExecutionContext`
 * that streams every runner artifact (screenshots, API traces, DB diffs, logs)
 * into a backing `EvidenceStore`.
 */
export class PersistentEvidenceCollector implements EvidenceCollector {
  private readonly items: EvidenceItem[] = [];
  private readonly store: EvidenceStore;
  private readonly projectId: string;
  private readonly testRunId?: string;
  private readonly testExecutionId?: string;

  constructor(params: {
    store: EvidenceStore;
    projectId: string;
    testRunId?: string;
    testExecutionId?: string;
  }) {
    this.store = params.store;
    this.projectId = params.projectId;
    this.testRunId = params.testRunId;
    this.testExecutionId = params.testExecutionId;
  }

  /**
   * Records an evidence item, automatically flushing inline `content` payloads
   * to `EvidenceStore` when no pre-saved `uri` is supplied.
   */
  async record(
    item: Omit<EvidenceItem, 'id' | 'capturedAt'>
  ): Promise<EvidenceItem> {
    let uri = item.uri;
    let sha256 = item.sha256;
    let sizeBytes = item.sizeBytes;
    let id = `ev_${randomUUID().slice(0, 12)}`;

    // Persist inline content to disk/DB unless the caller already saved it and supplied a URI
    if (!uri && item.content !== undefined) {
      const isStr = typeof item.content === 'string';
      const ext =
        item.mimeType === 'image/png'
          ? 'png'
          : item.mimeType === 'application/zip'
            ? 'zip'
            : isStr && item.mimeType?.startsWith('text/')
              ? 'log'
              : 'json';
      const contentPayload: Buffer | string | Record<string, unknown> =
        Buffer.isBuffer(item.content)
          ? item.content
          : typeof item.content === 'string'
            ? item.content
            : item.content !== null && typeof item.content === 'object'
              ? (item.content as Record<string, unknown>)
              : String(item.content);
      const saved = await this.store.saveArtifact({
        projectId: this.projectId,
        testRunId: this.testRunId,
        testExecutionId: this.testExecutionId,
        kind: item.kind,
        filename: `${item.stepId ?? 'step'}_${item.kind.toLowerCase()}.${ext}`,
        content: contentPayload,
        mimeType: item.mimeType,
        summary: item.summary,
        metadata: item.metadata,
        redactSecrets: true,
      });
      id = saved.id;
      uri = saved.uri ?? undefined;
      sha256 = saved.sha256 ?? undefined;
      sizeBytes = saved.sizeBytes ?? undefined;
    }

    const entry: EvidenceItem = {
      ...item,
      id,
      uri,
      sha256,
      sizeBytes,
      content:
        item.content && typeof item.content === 'object' && !Buffer.isBuffer(item.content)
          ? redactHeadersAndSecrets(item.content)
          : item.content,
      capturedAt: new Date().toISOString(),
    };
    this.items.push(entry);
    return entry;
  }

  /** Records a Playwright screenshot URI linked to `stepId`. */
  async recordScreenshot(
    stepId: string,
    uri: string,
    metadata?: Record<string, unknown>
  ): Promise<EvidenceItem> {
    return this.record({
      stepId,
      kind: 'SCREENSHOT',
      uri,
      mimeType: 'image/png',
      summary: `Screenshot for step ${stepId}`,
      metadata,
    });
  }

  /** Redacts and records an HTTP request/response trace for `stepId`. */
  async recordApiTrace(
    stepId: string,
    trace: ApiTraceRecord
  ): Promise<EvidenceItem> {
    const redacted = redactHeadersAndSecrets(trace);
    return this.record({
      stepId,
      kind: 'API_TRACE',
      mimeType: 'application/json',
      summary: `${redacted.method} ${redacted.url} -> ${redacted.statusCode ?? 'ERR'} (${redacted.durationMs}ms)`,
      content: redacted,
    });
  }

  /** Records a structured database before/after diff artifact for `stepId`. */
  async recordDbDiff(
    stepId: string,
    diff: DbDiffRecord
  ): Promise<EvidenceItem> {
    return this.record({
      stepId,
      kind: 'DB_DIFF',
      mimeType: 'application/json',
      summary: diff.diffSummary ?? diff.query,
      content: diff,
    });
  }

  /** Records browser console, page error, or server log snippets for `stepId`. */
  async recordLog(
    stepId: string,
    content: string,
    metadata?: Record<string, unknown>
  ): Promise<EvidenceItem> {
    return this.record({
      stepId,
      kind: 'SERVER_LOG',
      mimeType: 'text/plain',
      summary: `Log for step ${stepId}`,
      content,
      metadata,
    });
  }

  /** Returns a shallow copy of all evidence items recorded during this execution. */
  list(): EvidenceItem[] {
    return [...this.items];
  }

  /** Returns all evidence items captured during a specific DSL step. */
  getByStep(stepId: string): EvidenceItem[] {
    return this.items.filter((i) => i.stepId === stepId);
  }
}

export type { EvidenceKind };
/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/evidence-sdk' as const;

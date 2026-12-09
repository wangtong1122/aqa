/**
 * @module @aqa/engine-intelligence/analyzers/markdown-analyzer
 *
 * Line-oriented Markdown specification miner that extracts document headings, explicit
 * business rule / caliber / requirement IDs (`CAL-2026-V1`, `RULE-*`, `REQ-*`, `INV-*`),
 * normative domain invariants, documented HTTP endpoints, and SQL table/view references.
 *
 * Crucial design invariant: code fences are skipped to avoid extracting sample payloads
 * as live requirements, and every line is tested against {@link RETIRED_HINT_RE} so
 * retired endpoints/views are flagged (`markedRetired: true`) for accurate drift triage.
 */
import * as path from 'node:path';
import type {
  ExtractedDocEndpointRef,
  ExtractedDocEntityRef,
  ExtractedDocRuleCandidate,
  ExtractedMarkdownDoc,
} from '../types';

/** Bilingual cues indicating that a documented endpoint, table, or view has been retired/removed. */
const RETIRED_HINT_RE =
  /(下线|已下线|已废弃|已移除|已清理|已删除|废弃|deprecated|retired|removed|obsolete)/i;

/** Normative language cues identifying testable domain invariants inside requirement prose. */
const INVARIANT_HINT_RE =
  /(必须|严禁|禁止|不得|不能超过|守恒|恒等于|唯一约束|不可超过|仅允许|隔离|must\b|shall\b|never\b|cannot\s+exceed|invariant|strictly\s+forbidden|read-?only)/i;

/** Explicit requirement, caliber, rule, invariant, and security identifier patterns. */
const RULE_ID_RE = /\b((?:CAL-\d{4}-V\d+|RULE-[A-Z0-9_-]+|REQ-[A-Z0-9_-]+|BR-[A-Z0-9_-]+|INV-[A-Z0-9_-]+|SEC-[A-Z0-9_-]+))\b/g;

/** Matches explicit `HTTP_METHOD /api/...` contract mentions in prose or markdown tables. */
const METHOD_ENDPOINT_RE =
  /\b(GET|POST|PUT|DELETE|PATCH)\s+`?(\/(?:company-api|api|v\d+)\/[a-zA-Z0-9_/:{}.-]+)`?/g;

/** Matches backtick-wrapped endpoint paths when no explicit HTTP verb precedes them. */
const STANDALONE_ENDPOINT_RE =
  /`(\/(?:company-api|api)\/[a-zA-Z0-9_/:{}.-]+)`/g;

/** Matches conventional physical table and governed AI view identifiers in domain specs. */
const TABLE_REF_RE = /\b((?:t_fin|t_sys)_[a-z0-9_]+)\b/g;
const VIEW_REF_RE = /\b(v_ai_[a-z0-9_]+)\b/g;

/** Strips Markdown bullet, heading, table pipe, and inline-code formatting for clean rule text. */
function cleanLine(line: string): string {
  return line
    .replace(/^[-*>\s#|\d.]+/, '')
    .replace(/\|/g, ' ')
    .replace(/`/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

/** Deterministic FNV-1a base-36 digest used to synthesize stable `DOC-INV-*` codes. */
function makeShortHash(text: string): string {
  let h = 2166136261;
  for (let i = 0; i < text.length; i += 1) {
    h ^= text.charCodeAt(i);
    h = Math.imul(h, 16777619) >>> 0;
  }
  return h.toString(36).toUpperCase().slice(0, 6);
}

/**
 * Parses Markdown documentation to extract headings, explicit rule/caliber IDs
 * (CAL-2026-V1, RULE-*, REQ-*, INV-*), business invariants, documented endpoints,
 * and table/view references (including retired/deprecated context flags).
 */
export function analyzeMarkdownDoc(content: string, relPath: string): ExtractedMarkdownDoc {
  const lines = content.split(/\r?\n/);
  const headings: Array<{ level: number; text: string }> = [];
  const ruleCandidates: ExtractedDocRuleCandidate[] = [];
  const endpointRefs: ExtractedDocEndpointRef[] = [];
  const entityRefs: ExtractedDocEntityRef[] = [];

  const seenRules = new Set<string>();
  const seenEndpoints = new Set<string>();
  const seenEntities = new Set<string>();

  let currentHeading = path.basename(relPath, '.md');
  let docTitle = currentHeading;
  let inCodeFence = false;

  for (let idx = 0; idx < lines.length; idx += 1) {
    const rawLine = lines[idx];
    const trimmed = rawLine.trim();

    // Skip fenced code blocks (example JSON, curl commands, SQL snippets) so prose
    // requirement extraction does not generate spurious rules from sample code.
    if (trimmed.startsWith('```')) {
      inCodeFence = !inCodeFence;
      continue;
    }
    if (inCodeFence || !trimmed) continue;

    // Track active section heading hierarchy (H1 establishes docTitle fallback)
    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const level = hMatch[1].length;
      const text = hMatch[2].replace(/#+\s*$/, '').trim();
      headings.push({ level, text });
      currentHeading = text;
      if (level === 1 && docTitle === path.basename(relPath, '.md')) {
        docTitle = text;
      }
    }

    const lineMarkedRetired = RETIRED_HINT_RE.test(trimmed);

    // Collect endpoints on this line
    const lineEndpoints: string[] = [];
    let m: RegExpExecArray | null;
    METHOD_ENDPOINT_RE.lastIndex = 0;
    while ((m = METHOD_ENDPOINT_RE.exec(trimmed)) !== null) {
      const method = m[1];
      const epPath = m[2].replace(/[),.;]+$/, '');
      const key = `${method}:${epPath}`;
      lineEndpoints.push(key);
      if (!seenEndpoints.has(key)) {
        seenEndpoints.add(key);
        endpointRefs.push({
          method,
          path: epPath,
          context: cleanLine(trimmed).slice(0, 220),
          markedRetired: lineMarkedRetired,
        });
      }
    }

    STANDALONE_ENDPOINT_RE.lastIndex = 0;
    while ((m = STANDALONE_ENDPOINT_RE.exec(trimmed)) !== null) {
      const epPath = m[1].replace(/[),.;]+$/, '');
      const alreadyMethodScoped = lineEndpoints.some((e) => e.endsWith(`:${epPath}`));
      if (!alreadyMethodScoped) {
        lineEndpoints.push(epPath);
        if (!seenEndpoints.has(epPath)) {
          seenEndpoints.add(epPath);
          endpointRefs.push({
            path: epPath,
            context: cleanLine(trimmed).slice(0, 220),
            markedRetired: lineMarkedRetired,
          });
        }
      }
    }

    // Collect table & view references on this line
    const lineTables: string[] = [];
    const lineViews: string[] = [];

    TABLE_REF_RE.lastIndex = 0;
    while ((m = TABLE_REF_RE.exec(trimmed)) !== null) {
      const tbl = m[1];
      lineTables.push(tbl);
      const entKey = `TABLE::${tbl}`;
      if (!seenEntities.has(entKey)) {
        seenEntities.add(entKey);
        entityRefs.push({
          name: tbl,
          kind: 'TABLE',
          context: cleanLine(trimmed).slice(0, 220),
          markedRetired: lineMarkedRetired,
        });
      }
    }

    VIEW_REF_RE.lastIndex = 0;
    while ((m = VIEW_REF_RE.exec(trimmed)) !== null) {
      const view = m[1];
      lineViews.push(view);
      const entKey = `VIEW::${view}`;
      if (!seenEntities.has(entKey)) {
        seenEntities.add(entKey);
        entityRefs.push({
          name: view,
          kind: 'VIEW',
          context: cleanLine(trimmed).slice(0, 220),
          markedRetired: lineMarkedRetired,
        });
      }
    }

    // Extract explicit Rule/Requirement/Caliber IDs
    RULE_ID_RE.lastIndex = 0;
    let foundExplicitRule = false;
    while ((m = RULE_ID_RE.exec(trimmed)) !== null) {
      foundExplicitRule = true;
      const code = m[1];
      if (!seenRules.has(code)) {
        seenRules.add(code);
        const cleaned = cleanLine(trimmed);
        ruleCandidates.push({
          code,
          title: cleaned.slice(0, 140) || code,
          description: cleaned.slice(0, 500),
          kind: 'RULE_ID',
          filePath: relPath,
          sectionHeading: currentHeading,
          referencedEndpoints: Array.from(new Set(lineEndpoints)),
          referencedTables: Array.from(new Set(lineTables)),
          referencedViews: Array.from(new Set(lineViews)),
          markedRetired: lineMarkedRetired,
        });
      }
    }

    // Extract normative business invariant lines (capped per document to avoid noise)
    if (
      !foundExplicitRule &&
      ruleCandidates.length < 25 &&
      trimmed.length >= 16 &&
      trimmed.length <= 360 &&
      INVARIANT_HINT_RE.test(trimmed) &&
      (lineEndpoints.length > 0 ||
        lineTables.length > 0 ||
        lineViews.length > 0 ||
        /(财务|成本|收入|权限|隔离|口径|单价|容量|脱敏|安全视图|校验|预算|合同|refund|amount|permission|tenant|balance|unique)/i.test(
          trimmed,
        ))
    ) {
      const cleaned = cleanLine(trimmed);
      const code = `DOC-INV-${makeShortHash(`${relPath}:${cleaned}`)}`;
      if (!seenRules.has(code)) {
        seenRules.add(code);
        ruleCandidates.push({
          code,
          title: cleaned.slice(0, 120),
          description: cleaned.slice(0, 500),
          kind: 'INVARIANT',
          filePath: relPath,
          sectionHeading: currentHeading,
          referencedEndpoints: Array.from(new Set(lineEndpoints)),
          referencedTables: Array.from(new Set(lineTables)),
          referencedViews: Array.from(new Set(lineViews)),
          markedRetired: lineMarkedRetired,
        });
      }
    }
  }

  return {
    filePath: relPath,
    title: docTitle,
    headings: headings.slice(0, 80),
    ruleCandidates,
    endpointRefs,
    entityRefs,
  };
}

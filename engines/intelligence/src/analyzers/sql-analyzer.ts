/**
 * @module @aqa/engine-intelligence/analyzers/sql-analyzer
 *
 * Dialect-tolerant SQL DDL parser supporting MySQL and PostgreSQL migration scripts.
 * Uses balanced-parenthesis scanning (rather than greedy regexes) to reliably parse
 * nested column types (`DECIMAL(18, 2)`), composite `PRIMARY KEY` / `UNIQUE KEY` /
 * `FOREIGN KEY` constraints, column comments (encoding status enums), and governed
 * `CREATE [OR REPLACE] VIEW v_ai_*` safe analytics views.
 */
import type {
  ExtractedSqlColumn,
  ExtractedSqlTable,
  ExtractedSqlUniqueKey,
  ExtractedSqlView,
} from '../types';

/** Strips SQL schema qualifiers (`db.table` -> `table`) and backtick/quote/bracket delimiters. */
function unquoteIdent(raw: string): string {
  const parts = raw
    .trim()
    .split('.')
    .map((p) => p.trim().replace(/^[`"\[]|[`"\]]$/g, ''));
  return parts[parts.length - 1] ?? raw.trim();
}

/**
 * Splits a `CREATE TABLE (...)` body on top-level commas only, respecting nested
 * parentheses (e.g. `DECIMAL(18, 2)` or `UNIQUE KEY (a, b)`) and string literals.
 */
function splitTopLevelCommas(body: string): string[] {
  const parts: string[] = [];
  let current = '';
  let depth = 0;
  let inSingle = false;
  let inDouble = false;

  for (let i = 0; i < body.length; i += 1) {
    const ch = body[i];
    if (ch === "'" && !inDouble && body[i - 1] !== '\\') {
      inSingle = !inSingle;
    } else if (ch === '"' && !inSingle && body[i - 1] !== '\\') {
      inDouble = !inDouble;
    } else if (!inSingle && !inDouble) {
      if (ch === '(') depth += 1;
      else if (ch === ')') depth = Math.max(0, depth - 1);
      else if (ch === ',' && depth === 0) {
        parts.push(current.trim());
        current = '';
        continue;
      }
    }
    current += ch;
  }

  if (current.trim()) parts.push(current.trim());
  return parts;
}

/** Parses a comma-separated SQL index/key column list, removing prefix lengths and sort directions. */
function parseColumnList(rawCols: string): string[] {
  return rawCols
    .split(',')
    .map((col) => unquoteIdent(col.replace(/\(\d+\)/g, '').replace(/\s+(ASC|DESC)\b/gi, '')))
    .filter(Boolean);
}

/**
 * Parses SQL DDL statements: CREATE TABLE (columns, PRIMARY KEY, UNIQUE KEY, FOREIGN KEY, COMMENT)
 * and CREATE [OR REPLACE] VIEW (including v_ai_* AI safe views, base tables, and permission comments).
 */
export function analyzeSqlDdl(
  content: string,
  relPath: string,
): { tables: ExtractedSqlTable[]; views: ExtractedSqlView[] } {
  const tables: ExtractedSqlTable[] = [];
  const views: ExtractedSqlView[] = [];

  // Fast skip for pure INSERT seed scripts that contain no DDL
  if (!/\bCREATE\s+(?:TABLE|OR\s+REPLACE\s+VIEW|VIEW)\b/i.test(content)) {
    return { tables, views };
  }

  // 1. Parse CREATE TABLE blocks using balanced parenthesis scanning
  const tableHeaderRe =
    /\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([`"\w.]+)\s*\(/gi;
  let match: RegExpExecArray | null;
  while ((match = tableHeaderRe.exec(content)) !== null) {
    const tableName = unquoteIdent(match[1]);
    const bodyStart = tableHeaderRe.lastIndex;
    let depth = 1;
    let pos = bodyStart;
    let inSingle = false;

    // Scan forward with parenthesis-depth + single-quote tracking so commas or parens
    // inside `COMMENT '...'` strings or `DECIMAL(18,2)` never prematurely close the table.
    while (pos < content.length && depth > 0) {
      const ch = content[pos];
      if (ch === "'" && content[pos - 1] !== '\\') {
        inSingle = !inSingle;
      } else if (!inSingle) {
        if (ch === '(') depth += 1;
        else if (ch === ')') depth -= 1;
      }
      pos += 1;
    }

    const body = content.slice(bodyStart, Math.max(bodyStart, pos - 1));
    const tailEnd = content.indexOf(';', pos);
    const tail = content.slice(pos, tailEnd > pos ? tailEnd : pos + 300);
    const tableCommentMatch = tail.match(/\bCOMMENT\s*=?\s*'([^']*)'/i);

    const columns: ExtractedSqlColumn[] = [];
    const primaryKey: string[] = [];
    const uniqueKeys: ExtractedSqlUniqueKey[] = [];
    const foreignKeys: Array<{ column: string; refTable: string; refColumn: string }> = [];

    for (const rawItem of splitTopLevelCommas(body)) {
      const item = rawItem.replace(/^--.*$/gm, '').trim();
      if (!item) continue;

      // PRIMARY KEY (...)
      const pkMatch = item.match(/^(?:CONSTRAINT\s+[`"\w]+\s+)?PRIMARY\s+KEY\s*\(([^)]+)\)/i);
      if (pkMatch?.[1]) {
        primaryKey.push(...parseColumnList(pkMatch[1]));
        continue;
      }

      // UNIQUE KEY / UNIQUE INDEX / CONSTRAINT ... UNIQUE
      const ukMatch = item.match(
        /^(?:CONSTRAINT\s+([`"\w]+)\s+)?UNIQUE\s*(?:KEY|INDEX)?\s*([`"\w]+)?\s*\(([^)]+)\)/i,
      );
      if (ukMatch?.[3]) {
        const ukName = unquoteIdent(ukMatch[2] || ukMatch[1] || `uk_${uniqueKeys.length + 1}`);
        uniqueKeys.push({
          name: ukName,
          columns: parseColumnList(ukMatch[3]),
        });
        continue;
      }

      // FOREIGN KEY (...) REFERENCES table (...)
      const fkMatch = item.match(
        /^(?:CONSTRAINT\s+[`"\w]+\s+)?FOREIGN\s+KEY\s*\(([^)]+)\)\s*REFERENCES\s+([`"\w.]+)\s*\(([^)]+)\)/i,
      );
      if (fkMatch?.[1] && fkMatch?.[2] && fkMatch?.[3]) {
        foreignKeys.push({
          column: parseColumnList(fkMatch[1])[0] ?? unquoteIdent(fkMatch[1]),
          refTable: unquoteIdent(fkMatch[2]),
          refColumn: parseColumnList(fkMatch[3])[0] ?? unquoteIdent(fkMatch[3]),
        });
        continue;
      }

      // Skip plain KEY / INDEX / FULLTEXT / CHECK
      if (/^(?:KEY|INDEX|FULLTEXT|SPATIAL|CHECK)\b/i.test(item)) {
        continue;
      }

      // Column definition
      const colMatch = item.match(/^([`"\w]+)\s+([a-zA-Z0-9_]+(?:\([^)]*\))?)(.*)$/s);
      if (colMatch?.[1] && colMatch?.[2]) {
        const colName = unquoteIdent(colMatch[1]);
        const dataType = colMatch[2];
        const rest = colMatch[3] ?? '';
        const colComment = rest.match(/\bCOMMENT\s+'([^']*)'/i)?.[1];
        columns.push({
          name: colName,
          dataType,
          notNull: /\bNOT\s+NULL\b/i.test(rest),
          comment: colComment,
        });
        if (/\bPRIMARY\s+KEY\b/i.test(rest)) {
          primaryKey.push(colName);
        }
        if (/\bUNIQUE\b/i.test(rest)) {
          uniqueKeys.push({ name: `uk_${colName}`, columns: [colName] });
        }
      }
    }

    tables.push({
      name: tableName,
      filePath: relPath,
      comment: tableCommentMatch?.[1],
      columns,
      primaryKey: Array.from(new Set(primaryKey)),
      uniqueKeys,
      foreignKeys,
    });
  }

  // 2. Parse CREATE [OR REPLACE] VIEW statements
  const viewRe =
    /\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:ALGORITHM\s*=\s*\w+\s+)?(?:DEFINER\s*=\s*\S+\s+)?(?:SQL\s+SECURITY\s+\w+\s+)?VIEW\s+([`"\w.]+)\s+AS\s+([\s\S]*?);/gi;
  while ((match = viewRe.exec(content)) !== null) {
    const viewName = unquoteIdent(match[1]);
    const selectSql = match[2] ?? '';

    const baseTables = new Set<string>();
    const fromJoinRe = /\b(?:FROM|JOIN)\s+([`"\w.]+)/gi;
    let fj: RegExpExecArray | null;
    while ((fj = fromJoinRe.exec(selectSql)) !== null) {
      const tbl = unquoteIdent(fj[1]);
      if (tbl && !/^(select|dual|lateral)$/i.test(tbl)) {
        baseTables.add(tbl);
      }
    }

    // Extract projected column aliases (`AS alias_name`)
    const columns = new Set<string>();
    const aliasRe = /\bAS\s+`?([a-zA-Z_][a-zA-Z0-9_]*)`?/gi;
    let al: RegExpExecArray | null;
    while ((al = aliasRe.exec(selectSql)) !== null) {
      if (al[1]) columns.add(al[1]);
    }

    // Extract permission hints mentioned in SQL view comments (e.g. finops:rate:view_raw)
    const permissionHints = new Set<string>();
    const permRe = /\b((?:finops|system|admin):[a-z0-9:_-]+)\b/gi;
    let pm: RegExpExecArray | null;
    while ((pm = permRe.exec(selectSql)) !== null) {
      if (pm[1]) permissionHints.add(pm[1]);
    }

    views.push({
      name: viewName,
      filePath: relPath,
      isAiSafeView: viewName.toLowerCase().startsWith('v_ai_'),
      baseTables: Array.from(baseTables),
      columns: Array.from(columns),
      permissionHints: Array.from(permissionHints),
    });
  }

  return { tables, views };
}

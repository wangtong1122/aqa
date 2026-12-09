/**
 * @module @aqa/engine-intelligence/analyzers/vue-analyzer
 *
 * Static analyzer for Vue 3 Single File Components (`.vue` via `@vue/compiler-sfc`)
 * and Vue Router / navigation TypeScript modules (via `ts-morph` AST).
 *
 * Discovers:
 * - Page titles, interactive UI controls (`el-button`, `el-form`, `el-drawer`, `el-dialog`, `el-table`)
 * - Frontend API calls (`requestFinops`, `axios`, `fetch`) and permission checks (`canUsePermission`)
 * - Routed paths, lazy-loaded component references (for `ROUTE --MAPS_TO--> PAGE` wiring),
 *   and `meta.requiredPermissions` RBAC guards.
 */
import * as path from 'node:path';
import { parse as parseSfc } from '@vue/compiler-sfc';
import { Project, SyntaxKind, type Expression, type ObjectLiteralExpression } from 'ts-morph';
import type { ExtractedVueAction, ExtractedVuePage, ExtractedVueRoute } from '../types';

/** Strips Vue mustache interpolations and nested HTML tags to derive clean control labels. */
function cleanText(raw: string): string {
  return raw
    .replace(/\{\{[^}]+\}\}/g, '')
    .replace(/<[^>]+>/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

/** Reads a static or bound HTML attribute value (`attr="..."` or `:attr="..."`) from a tag header. */
function extractAttr(attrs: string, attrName: string): string | undefined {
  const re = new RegExp(`(?:^|\\s):?${attrName}\\s*=\\s*["']([^"']+)["']`);
  const match = attrs.match(re);
  return match?.[1]?.trim();
}

/** Extracts the Vue `@click` / `v-on:click` handler expression attached to an interactive element. */
function extractClickHandler(attrs: string): string | undefined {
  const match = attrs.match(/(?:@click|v-on:click)(?:\.[a-z]+)*\s*=\s*["']([^"']+)["']/);
  return match?.[1]?.trim();
}

/**
 * Parses a Vue 3 Single File Component (.vue) using @vue/compiler-sfc to extract
 * page titles, interactive UI controls (buttons, forms, drawers, dialogs, tables),
 * API calls (requestFinops, axios, fetch), and permission checks.
 */
export function analyzeVueSfc(content: string, relPath: string): ExtractedVuePage {
  const baseName = path.basename(relPath, '.vue');
  const lowerPath = relPath.toLowerCase();
  const isPage =
    lowerPath.includes('/pages/') ||
    lowerPath.includes('/views/') ||
    baseName.endsWith('Page') ||
    baseName.endsWith('View');

  // Extract template and script blocks via official `@vue/compiler-sfc`, falling back to
  // resilient regex extraction if a component uses experimental or partially valid syntax.
  let templateContent = '';
  let scriptContent = '';

  try {
    const parsed = parseSfc(content, { filename: relPath });
    templateContent = parsed.descriptor.template?.content ?? '';
    scriptContent = [
      parsed.descriptor.script?.content ?? '',
      parsed.descriptor.scriptSetup?.content ?? '',
    ]
      .filter(Boolean)
      .join('\n');
  } catch {
    // Resilient fallback if SFC has non-standard syntax
    const tplMatch = content.match(/<template[^>]*>([\s\S]*?)<\/template>/i);
    templateContent = tplMatch?.[1] ?? '';
    const scriptMatches = content.match(/<script[^>]*>([\s\S]*?)<\/script>/gi) ?? [];
    scriptContent = scriptMatches.join('\n');
  }

  // Extract page title from h1/h2, page-header, or card header
  let title = baseName;
  const headingMatch = templateContent.match(/<h[12][^>]*>([\s\S]*?)<\/h[12]>/i);
  if (headingMatch?.[1]) {
    const candidate = cleanText(headingMatch[1]);
    if (candidate.length >= 2) title = candidate;
  } else {
    const pageHeaderMatch = templateContent.match(/<el-page-header[^>]*content\s*=\s*["']([^"']+)["']/i);
    if (pageHeaderMatch?.[1]) {
      title = pageHeaderMatch[1].trim();
    }
  }

  const actions: ExtractedVueAction[] = [];
  const seenActions = new Set<string>();
  const pushAction = (action: ExtractedVueAction): void => {
    const key = `${action.kind}::${action.label}::${action.handler ?? ''}`;
    if (!seenActions.has(key)) {
      seenActions.add(key);
      actions.push(action);
    }
  };

  // Buttons (<el-button>, <button>, <a-button>, <n-button>)
  const buttonRe = /<(el-button|button|a-button|n-button)([^>]*)>([\s\S]*?)<\/\1>/gi;
  let match: RegExpExecArray | null;
  while ((match = buttonRe.exec(templateContent)) !== null) {
    const tag = match[1];
    const attrs = match[2] ?? '';
    const inner = cleanText(match[3] ?? '');
    const handler = extractClickHandler(attrs);
    const label = inner || extractAttr(attrs, 'title') || extractAttr(attrs, 'aria-label') || handler || 'Button';
    pushAction({
      kind: 'button',
      label,
      handler,
      componentTag: tag,
    });
  }

  // Forms (<el-form>, <form>)
  const formRe = /<(el-form|form)([^>]*)>/gi;
  let formIndex = 0;
  while ((match = formRe.exec(templateContent)) !== null) {
    formIndex += 1;
    const tag = match[1];
    const attrs = match[2] ?? '';
    const model = extractAttr(attrs, 'model') ?? extractAttr(attrs, 'ref') ?? `form_${formIndex}`;
    const submitHandler = attrs.match(/@submit(?:\.[a-z]+)*\s*=\s*["']([^"']+)["']/)?.[1];
    pushAction({
      kind: 'form',
      label: `Form:${model}`,
      handler: submitHandler,
      componentTag: tag,
    });
  }

  // Drawers & Dialogs (<el-drawer>, <el-dialog>, *Drawer, *Dialog)
  const overlayRe = /<(el-drawer|el-dialog|[A-Z][A-Za-z0-9]*(?:Drawer|Dialog))([^>]*)\/?>(?:)/g;
  while ((match = overlayRe.exec(templateContent)) !== null) {
    const tag = match[1];
    const attrs = match[2] ?? '';
    const kind = tag.toLowerCase().includes('drawer') ? 'drawer' : 'dialog';
    const label = extractAttr(attrs, 'title') ?? tag;
    pushAction({
      kind,
      label,
      componentTag: tag,
    });
  }

  // Tables (<el-table>, <table>)
  const tableRe = /<(el-table|table)([^>]*)>/gi;
  let tableIndex = 0;
  while ((match = tableRe.exec(templateContent)) !== null) {
    tableIndex += 1;
    const tag = match[1];
    const attrs = match[2] ?? '';
    const dataVar = extractAttr(attrs, 'data') ?? `table_${tableIndex}`;
    pushAction({
      kind: 'table',
      label: `Table:${dataVar}`,
      componentTag: tag,
    });
  }

  // Extract API client calls from script section
  const apiCalls = new Set<string>();
  const requestFinopsRe = /requestFinops(?:<[^>]*>)?\s*\(\s*["'`]([^"'`]+)["'`]/g;
  while ((match = requestFinopsRe.exec(scriptContent)) !== null) {
    if (match[1]) apiCalls.add(match[1]);
  }
  const axiosRe =
    /(?:axios|http|apiClient)\s*\.\s*(?:get|post|put|delete|patch)\s*(?:<[^>]*>)?\s*\(\s*["'`]([^"'`]+)["'`]/gi;
  while ((match = axiosRe.exec(scriptContent)) !== null) {
    if (match[1]) apiCalls.add(match[1]);
  }
  const fetchRe = /\bfetch\s*\(\s*["'`]((?:https?:\/\/[^"'`]+|\/[^"'`]+))["'`]/g;
  while ((match = fetchRe.exec(scriptContent)) !== null) {
    if (match[1]) apiCalls.add(match[1]);
  }

  // Extract permission checks
  const permissionsChecked = new Set<string>();
  const permCallRe = /(?:canUsePermission|hasPermission|checkPermission)\s*\(\s*["'`]([^"'`]+)["'`]/g;
  while ((match = permCallRe.exec(scriptContent)) !== null) {
    if (match[1]) permissionsChecked.add(match[1]);
  }
  const permLiteralRe = /["']((?:finops|system|admin|chat|model|skill):[a-z0-9:_-]+)["']/gi;
  while ((match = permLiteralRe.exec(scriptContent)) !== null) {
    if (match[1]) permissionsChecked.add(match[1]);
  }

  return {
    name: baseName,
    title,
    filePath: relPath,
    actions: actions.slice(0, 60),
    apiCalls: Array.from(apiCalls),
    permissionsChecked: Array.from(permissionsChecked),
    isPage,
  };
}

/**
 * Evaluates lightweight constant expressions inside Vue Router `path`, `name`, and `title`
 * properties (string literals, top-level `const` references, template literals, and route helper calls).
 */
function resolveStringExpression(
  expr: Expression | undefined,
  constStrings: Map<string, string>,
): string | undefined {
  if (!expr) return undefined;
  if (
    expr.isKind(SyntaxKind.StringLiteral) ||
    expr.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)
  ) {
    return expr.getLiteralText();
  }
  if (expr.isKind(SyntaxKind.Identifier)) {
    return constStrings.get(expr.getText());
  }
  if (expr.isKind(SyntaxKind.TemplateExpression)) {
    let result = expr.getHead().getLiteralText();
    for (const span of expr.getTemplateSpans()) {
      const resolved = resolveStringExpression(span.getExpression(), constStrings);
      result += resolved ?? `:${span.getExpression().getText()}`;
      result += span.getLiteral().getLiteralText();
    }
    return result;
  }
  if (expr.isKind(SyntaxKind.CallExpression)) {
    const callee = expr.getExpression().getText();
    const args = expr.getArguments();
    if (args.length === 1 && args[0].isKind(SyntaxKind.StringLiteral)) {
      const slug = args[0].getLiteralText();
      if (callee.toLowerCase().includes('portfolio')) {
        return `/projectpilot/portfolio/${slug}`;
      }
      if (callee.toLowerCase().includes('maintenance')) {
        return `/projectpilot/maintenance/${slug}`;
      }
      return `/${callee.replace(/Path$/i, '').toLowerCase()}/${slug}`;
    }
  }
  return undefined;
}

/** Extracts literal RBAC permission scopes from a route `requiredPermissions` array expression. */
function extractStringArrayFromExpr(expr: Expression | undefined): string[] {
  if (!expr) return [];
  if (expr.isKind(SyntaxKind.ArrayLiteralExpression)) {
    const out: string[] = [];
    for (const el of expr.getElements()) {
      if (el.isKind(SyntaxKind.StringLiteral)) {
        out.push(el.getLiteralText());
      } else {
        const text = el.getText();
        const permMatches = text.match(/["']([a-z0-9_:-]+:[a-z0-9_:-]+)["']/gi);
        if (permMatches) {
          for (const pm of permMatches) {
            out.push(pm.slice(1, -1));
          }
        }
      }
    }
    return out;
  }
  return [];
}

/** Looks up the initializer expression for a named property on a TypeScript object literal AST node. */
function getObjectPropExpr(obj: ObjectLiteralExpression, name: string): Expression | undefined {
  const prop = obj.getProperty(name);
  if (prop && prop.isKind(SyntaxKind.PropertyAssignment)) {
    return prop.getInitializer();
  }
  return undefined;
}

/**
 * Extracts Vue Router route objects and navigation menu definitions (including
 * meta.requiredPermissions and titles) from router/navigation TypeScript files.
 */
export function analyzeVueRouter(content: string, relPath: string): ExtractedVueRoute[] {
  // Fast guard: skip non-router TypeScript files so ts-morph is only invoked on router/menu definitions.
  const lower = relPath.toLowerCase();
  const looksLikeRouter =
    lower.includes('router') ||
    lower.includes('routes') ||
    lower.includes('navigation') ||
    content.includes('createRouter') ||
    content.includes('RouteRecordRaw') ||
    content.includes('requiredPermissions');

  if (!looksLikeRouter) {
    return [];
  }

  // Parse the router module into an in-memory AST to evaluate const string paths & route objects.
  const project = new Project({
    useInMemoryFileSystem: true,
    skipFileDependencyResolution: true,
  });

  const sourceFile = project.createSourceFile(relPath, content, { overwrite: true });

  // Collect top-level string constants so computed route paths (`path: basePath`) resolve statically.
  const constStrings = new Map<string, string>();
  for (const decl of sourceFile.getVariableDeclarations()) {
    const init = decl.getInitializer();
    if (!init) continue;
    if (
      init.isKind(SyntaxKind.StringLiteral) ||
      init.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)
    ) {
      constStrings.set(decl.getName(), init.getLiteralText());
    }
  }

  const routes: ExtractedVueRoute[] = [];
  const seen = new Set<string>();

  // Walk every object literal declaring a `path` property and merge top-level & `meta.*` RBAC guards.
  for (const obj of sourceFile.getDescendantsOfKind(SyntaxKind.ObjectLiteralExpression)) {
    const pathExpr = getObjectPropExpr(obj, 'path');
    if (!pathExpr) continue;

    const resolvedPath = resolveStringExpression(pathExpr, constStrings);
    if (!resolvedPath || (!resolvedPath.startsWith('/') && !resolvedPath.includes('/'))) {
      continue;
    }

    const name = resolveStringExpression(getObjectPropExpr(obj, 'name'), constStrings);
    const componentExpr = getObjectPropExpr(obj, 'component');
    const component = componentExpr ? componentExpr.getText().slice(0, 120) : undefined;

    let title =
      resolveStringExpression(getObjectPropExpr(obj, 'title'), constStrings) ??
      resolveStringExpression(getObjectPropExpr(obj, 'label'), constStrings);
    let authCode = resolveStringExpression(getObjectPropExpr(obj, 'authCode'), constStrings);
    const perms = new Set<string>(
      extractStringArrayFromExpr(getObjectPropExpr(obj, 'requiredPermissions')),
    );

    const metaExpr = getObjectPropExpr(obj, 'meta');
    if (metaExpr && metaExpr.isKind(SyntaxKind.ObjectLiteralExpression)) {
      title = title ?? resolveStringExpression(getObjectPropExpr(metaExpr, 'title'), constStrings);
      authCode =
        authCode ?? resolveStringExpression(getObjectPropExpr(metaExpr, 'authCode'), constStrings);
      for (const p of extractStringArrayFromExpr(
        getObjectPropExpr(metaExpr, 'requiredPermissions'),
      )) {
        perms.add(p);
      }
    }

    const key = `${resolvedPath}::${Array.from(perms).sort().join(',')}`;
    if (seen.has(key)) continue;
    seen.add(key);

    routes.push({
      path: resolvedPath,
      name,
      title: title ?? name ?? resolvedPath,
      component,
      requiredPermissions: Array.from(perms),
      authCode,
      filePath: relPath,
    });
  }

  return routes;
}

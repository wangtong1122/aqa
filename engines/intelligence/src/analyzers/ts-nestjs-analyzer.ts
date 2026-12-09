/**
 * @module @aqa/engine-intelligence/analyzers/ts-nestjs-analyzer
 *
 * AST-driven TypeScript & Prisma static analyzer powered by `ts-morph`.
 *
 * Extracts:
 * - NestJS `@Controller` routes (with normalized uppercase `method`, `hasPathParams`,
 *   `pathParams`, `@UseGuards`, `@Permissions`, and constructor-injected service deps)
 * - `@Injectable` services and Prisma delegate model calls (`this.prisma.<model>.*`)
 * - TypeScript & Prisma domain `enum` definitions for lifecycle state-machine synthesis
 * - Frontend HTTP client calls (`requestFinops`, `axios`, `fetch`)
 * - Prisma `model` definitions (`@@map`, `@@unique`, `@id`, `@unique`)
 */
import { Project, SyntaxKind, type Decorator } from 'ts-morph';
import type {
  ExtractedApiEndpoint,
  ExtractedEnumInfo,
  ExtractedPrismaField,
  ExtractedPrismaModel,
  ExtractedServiceInfo,
} from '../types';

/** Maps NestJS route decorator names to canonical uppercase HTTP verbs. */
const HTTP_METHOD_DECORATORS = new Map<string, string>([
  ['Get', 'GET'],
  ['Post', 'POST'],
  ['Put', 'PUT'],
  ['Delete', 'DELETE'],
  ['Patch', 'PATCH'],
  ['All', 'ALL'],
  ['Sse', 'GET'],
  ['Head', 'HEAD'],
  ['Options', 'OPTIONS'],
]);

/** Removes surrounding single, double, or backtick quotes from a raw AST literal. */
function stripQuotes(raw: string): string {
  const trimmed = raw.trim();
  if (
    (trimmed.startsWith('"') && trimmed.endsWith('"')) ||
    (trimmed.startsWith("'") && trimmed.endsWith("'")) ||
    (trimmed.startsWith('`') && trimmed.endsWith('`'))
  ) {
    return trimmed.slice(1, -1);
  }
  return trimmed;
}

/** Joins a NestJS `@Controller(prefix)` path and method sub-path cleanly with a leading `/`. */
function combineRoutePath(prefix: string, suffix: string): string {
  const p = prefix.trim().replace(/^\/+|\/+$/g, '');
  const s = suffix.trim().replace(/^\/+|\/+$/g, '');
  if (!p && !s) return '/';
  if (!p) return `/${s}`;
  if (!s) return `/${p}`;
  return `/${p}/${s}`.replace(/\/+/g, '/');
}

/** Extracts NestJS/Express `:param`, OpenAPI `{param}`, or `*` dynamic segments from a route path. */
function extractTsPathParams(routePath: string): string[] {
  const params: string[] = [];
  const re = /\/:([a-zA-Z_][a-zA-Z0-9_]*)|\{([^}]+)\}|\/(\*)/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(routePath)) !== null) {
    const raw = (m[1] ?? m[2] ?? m[3] ?? '').split(':')[0]?.trim();
    if (raw && !params.includes(raw)) params.push(raw);
  }
  return params;
}

/** Reads the primary string route argument (or `{ path: '...' }` object literal) from a decorator. */
function extractFirstStringArg(decorator: Decorator): string {
  const args = decorator.getArguments();
  if (args.length === 0) return '';
  const first = args[0];
  if (
    first.isKind(SyntaxKind.StringLiteral) ||
    first.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)
  ) {
    return first.getLiteralText();
  }
  if (first.isKind(SyntaxKind.ObjectLiteralExpression)) {
    const pathProp = first.getProperty('path');
    if (pathProp && pathProp.isKind(SyntaxKind.PropertyAssignment)) {
      const init = pathProp.getInitializer();
      if (init && init.isKind(SyntaxKind.StringLiteral)) {
        return init.getLiteralText();
      }
    }
  }
  return '';
}

/** Collects flattened string or identifier arguments from a guard/permission decorator. */
function extractStringListArgs(decorator: Decorator): string[] {
  const values: string[] = [];
  for (const arg of decorator.getArguments()) {
    if (
      arg.isKind(SyntaxKind.StringLiteral) ||
      arg.isKind(SyntaxKind.NoSubstitutionTemplateLiteral)
    ) {
      values.push(arg.getLiteralText());
    } else if (arg.isKind(SyntaxKind.ArrayLiteralExpression)) {
      for (const el of arg.getElements()) {
        if (el.isKind(SyntaxKind.StringLiteral)) {
          values.push(el.getLiteralText());
        } else {
          values.push(stripQuotes(el.getText()));
        }
      }
    } else {
      values.push(stripQuotes(arg.getText()));
    }
  }
  return values.filter(Boolean);
}

/** Structured extraction result produced by {@link analyzeTypeScriptFile}. */
export interface TypeScriptAnalysisResult {
  apis: ExtractedApiEndpoint[];
  services: ExtractedServiceInfo[];
  enums: ExtractedEnumInfo[];
  frontendApiCalls: string[];
}

/**
 * Analyzes a TypeScript source file using ts-morph AST to extract NestJS controllers,
 * HTTP routes, guards/permissions, injectable services, Prisma model access, enums,
 * and frontend HTTP client calls.
 */
export function analyzeTypeScriptFile(
  content: string,
  relPath: string,
): TypeScriptAnalysisResult {
  const apis: ExtractedApiEndpoint[] = [];
  const services: ExtractedServiceInfo[] = [];
  const enums: ExtractedEnumInfo[] = [];
  const frontendApiCalls = new Set<string>();

  // Step 1: Cheap regex pass extracts frontend HTTP calls across every TS file
  // (including API wrapper modules that lack NestJS decorators) without paying AST parse cost.
  const requestFinopsRe = /requestFinops(?:<[^>]*>)?\s*\(\s*["'`]([^"'`]+)["'`]/g;
  let match: RegExpExecArray | null;
  while ((match = requestFinopsRe.exec(content)) !== null) {
    if (match[1]) frontendApiCalls.add(match[1]);
  }
  const axiosHttpRe =
    /(?:axios|http|apiClient|request)\s*\.\s*(?:get|post|put|delete|patch)\s*(?:<[^>]*>)?\s*\(\s*["'`]([^"'`]+)["'`]/gi;
  while ((match = axiosHttpRe.exec(content)) !== null) {
    if (match[1]) frontendApiCalls.add(match[1]);
  }
  const fetchRe = /\bfetch\s*\(\s*["'`]((?:https?:\/\/[^"'`]+|\/[^"'`]+))["'`]/g;
  while ((match = fetchRe.exec(content)) !== null) {
    if (match[1]) frontendApiCalls.add(match[1]);
  }

  // Fast-path skip: only instantiate an in-memory ts-morph AST Project when the file
  // actually declares NestJS decorators or TypeScript enums (saves ~85% CPU on large repos).
  const hasNestDecorators =
    content.includes('@Controller') ||
    content.includes('@Injectable') ||
    content.includes('@Get(') ||
    content.includes('@Post(');
  const hasEnum = /\benum\s+[A-Za-z0-9_]+/.test(content);

  if (!hasNestDecorators && !hasEnum) {
    return {
      apis,
      services,
      enums,
      frontendApiCalls: Array.from(frontendApiCalls),
    };
  }

  // Create isolated in-memory TypeScript compiler project with decorator metadata enabled
  // and dependency resolution disabled so missing node_modules in scanned repos never fail.
  const project = new Project({
    useInMemoryFileSystem: true,
    skipFileDependencyResolution: true,
    compilerOptions: {
      experimentalDecorators: true,
      allowJs: true,
    },
  });

  const sourceFile = project.createSourceFile(relPath, content, { overwrite: true });

  // Extract TypeScript enums (preferring explicit string initializer values over member names)
  for (const enumDecl of sourceFile.getEnums()) {
    const values = enumDecl.getMembers().map((m) => {
      const val = m.getValue();
      return typeof val === 'string' ? val : m.getName();
    });
    if (values.length > 0) {
      enums.push({
        name: enumDecl.getName(),
        language: 'typescript',
        filePath: relPath,
        values,
      });
    }
  }

  // Extract NestJS Controllers & Injectable Services, wiring constructor DI collaborators,
  // Prisma model delegate calls, and raw SQL table references per class.
  for (const cls of sourceFile.getClasses()) {
    const className = cls.getName() ?? 'AnonymousClass';
    const decorators = cls.getDecorators();
    const controllerDec = decorators.find((d) => d.getName() === 'Controller');
    const injectableDec = decorators.find((d) => d.getName() === 'Injectable');

    // Constructor dependency injection extraction: captures both TypeScript type annotations
    // (`private readonly svc: BillingService`) and explicit NestJS `@Inject(Token)` tokens.
    const injectedDeps = new Set<string>();
    for (const ctor of cls.getConstructors()) {
      for (const param of ctor.getParameters()) {
        const typeNode = param.getTypeNode();
        if (typeNode) {
          const typeName = typeNode.getText().replace(/<.*>/, '').trim();
          if (typeName && /^[A-Z]/.test(typeName) && typeName !== 'String' && typeName !== 'Number') {
            injectedDeps.add(typeName);
          }
        }
        const injectDec = param.getDecorator('Inject');
        if (injectDec) {
          for (const arg of extractStringListArgs(injectDec)) {
            if (arg) injectedDeps.add(arg);
          }
        }
      }
    }

    // Detect Prisma delegate usage inside class body (e.g. `this.prisma.chatSession.findMany`),
    // ignoring internal Prisma methods starting with `$` (`$transaction`, `$queryRaw`).
    const classText = cls.getText();
    const prismaModelsUsed = new Set<string>();
    const prismaCallRe = /\bprisma\s*\.\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\./g;
    let pmMatch: RegExpExecArray | null;
    while ((pmMatch = prismaCallRe.exec(classText)) !== null) {
      const modelName = pmMatch[1];
      if (modelName && !modelName.startsWith('$')) {
        prismaModelsUsed.add(modelName);
      }
    }

    // Detect direct SQL table/view references inside raw queries or string literals
    const tableRefs = new Set<string>();
    const tableRe = /\b((?:t_fin|v_ai)_[a-z0-9_]+)\b/g;
    let tblMatch: RegExpExecArray | null;
    while ((tblMatch = tableRe.exec(classText)) !== null) {
      if (tblMatch[1]) tableRefs.add(tblMatch[1]);
    }

    // Controller branch: inherit class-level @Controller prefix, @UseGuards, and @Permissions
    // down onto every HTTP-decorated handler method (`@Get`, `@Post`, `@Put`, `@Delete`, `@Patch`, `@Sse`).
    if (controllerDec) {
      const basePath = extractFirstStringArg(controllerDec);
      const classGuards: string[] = [];
      const classPerms: string[] = [];

      // Collect class-wide security guards and RBAC scope decorators
      for (const dec of decorators) {
        const name = dec.getName();
        if (name === 'UseGuards') {
          classGuards.push(...extractStringListArgs(dec));
        } else if (
          name === 'Permissions' ||
          name === 'RequirePermissions' ||
          name === 'RequirePermission' ||
          name === 'Roles'
        ) {
          classPerms.push(...extractStringListArgs(dec));
        }
      }

      // Inspect every controller method for HTTP verb decorators & method-specific guards
      for (const method of cls.getMethods()) {
        const methodDecorators = method.getDecorators();
        const methodGuards = [...classGuards];
        const methodPerms = [...classPerms];
        const httpMatches: Array<{ httpMethod: string; subPath: string }> = [];

        for (const dec of methodDecorators) {
          const decName = dec.getName();
          const mappedHttp = HTTP_METHOD_DECORATORS.get(decName);
          if (mappedHttp) {
            httpMatches.push({
              httpMethod: mappedHttp,
              subPath: extractFirstStringArg(dec),
            });
          } else if (decName === 'UseGuards') {
            methodGuards.push(...extractStringListArgs(dec));
          } else if (
            decName === 'Permissions' ||
            decName === 'RequirePermissions' ||
            decName === 'RequirePermission' ||
            decName === 'Roles'
          ) {
            methodPerms.push(...extractStringListArgs(dec));
          } else if (decName === 'Public') {
            methodGuards.push('Public');
          }
        }

        if (httpMatches.length === 0) continue;

        const parameters = method
          .getParameters()
          .map((p) => p.getName())
          .filter(Boolean);

        const leadingDocs = method
          .getJsDocs()
          .map((doc) => doc.getDescription().trim())
          .filter(Boolean)
          .join(' ');

        for (const { httpMethod, subPath } of httpMatches) {
          const cleanMethod = httpMethod.trim().toUpperCase();
          const fullPath = combineRoutePath(basePath, subPath);
          const pathParams = extractTsPathParams(fullPath);
          apis.push({
            method: cleanMethod,
            path: fullPath,
            fullKey: `${cleanMethod}:${fullPath}`,
            controllerName: className,
            handlerName: method.getName(),
            framework: 'nestjs',
            filePath: relPath,
            guards: Array.from(new Set(methodGuards)),
            permissionsAll: Array.from(new Set(methodPerms)),
            permissionsAny: [],
            luiReadTool: false,
            serviceDependencies: Array.from(injectedDeps),
            tableReferences: Array.from(new Set([...tableRefs, ...prismaModelsUsed])),
            summary: leadingDocs || `${className}.${method.getName()}`,
            parameters,
            hasPathParams: pathParams.length > 0,
            pathParams,
          });
        }
      }
    } else if (injectableDec || className.endsWith('Service') || className.endsWith('Repository')) {
      services.push({
        name: className,
        framework: 'nestjs',
        filePath: relPath,
        dependencies: Array.from(injectedDeps),
        tableReferences: Array.from(tableRefs),
        prismaModelsUsed: Array.from(prismaModelsUsed),
      });
    }
  }

  return {
    apis,
    services,
    enums,
    frontendApiCalls: Array.from(frontendApiCalls),
  };
}

/**
 * Parses a Prisma schema file (`schema.prisma`) to extract models, mapped tables,
 * fields, unique constraints, and enums.
 */
export function analyzePrismaSchema(
  content: string,
  relPath: string,
): { models: ExtractedPrismaModel[]; enums: ExtractedEnumInfo[] } {
  const models: ExtractedPrismaModel[] = [];
  const enums: ExtractedEnumInfo[] = [];

  const modelRe = /\bmodel\s+([A-Za-z0-9_]+)\s*\{([\s\S]*?)\n[ \t]*\}/g;
  let match: RegExpExecArray | null;
  while ((match = modelRe.exec(content)) !== null) {
    const modelName = match[1];
    const body = match[2];
    const fields: ExtractedPrismaField[] = [];
    const uniqueConstraints: string[][] = [];
    let mappedTableName: string | undefined;

    // Parse each `model Name { ... }` block line-by-line, capturing `@@map` table names,
    // composite `@@unique([...])` keys, and scalar/relation field attributes (`@id`, `@unique`).
    for (const rawLine of body.split('\n')) {
      const line = rawLine.replace(/\/\/.*$/, '').trim();
      if (!line) continue;

      if (line.startsWith('@@map(')) {
        const m = line.match(/@@map\(\s*["']([^"']+)["']\s*\)/);
        if (m?.[1]) mappedTableName = m[1];
        continue;
      }

      if (line.startsWith('@@unique(')) {
        const m = line.match(/@@unique\(\s*\[([^\]]+)\]/);
        if (m?.[1]) {
          const cols = m[1]
            .split(',')
            .map((c) => c.trim().replace(/\(.*\)/, ''))
            .filter(Boolean);
          if (cols.length > 0) uniqueConstraints.push(cols);
        }
        continue;
      }

      if (line.startsWith('@@')) continue;

      const fieldMatch = line.match(/^([a-zA-Z_][a-zA-Z0-9_]*)\s+([A-Za-z0-9_[\]?]+)(.*)$/);
      if (fieldMatch) {
        const fieldName = fieldMatch[1];
        const rawType = fieldMatch[2];
        const attrs = fieldMatch[3] ?? '';
        fields.push({
          name: fieldName,
          type: rawType.replace(/\?$/, ''),
          isOptional: rawType.endsWith('?'),
          isId: attrs.includes('@id'),
          isUnique: attrs.includes('@unique'),
        });
      }
    }

    models.push({
      name: modelName,
      mappedTableName,
      filePath: relPath,
      fields,
      uniqueConstraints,
    });
  }

  // Parse Prisma `enum Name { ... }` blocks for lifecycle state-machine inference
  const enumRe = /\benum\s+([A-Za-z0-9_]+)\s*\{([\s\S]*?)\n[ \t]*\}/g;
  while ((match = enumRe.exec(content)) !== null) {
    const enumName = match[1];
    const values = match[2]
      .split('\n')
      .map((l) => l.replace(/\/\/.*$/, '').trim())
      .filter((l) => /^[A-Za-z_][A-Za-z0-9_]*$/.test(l));
    if (values.length > 0) {
      enums.push({
        name: enumName,
        language: 'prisma',
        filePath: relPath,
        values,
      });
    }
  }

  return { models, enums };
}

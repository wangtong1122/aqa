/**
 * @module @aqa/engine-intelligence/analyzers/java-spring-analyzer
 *
 * Regex + balanced-delimiter static parser for Java Spring Boot controllers, services,
 * MyBatis/JPA entity bindings (`@TableName` / `@Table`), and domain enums.
 *
 * Deliberately avoids requiring a JVM or javac toolchain so multi-language enterprise
 * repositories can be analyzed in milliseconds on any Node.js host.
 */
import type {
  ExtractedApiEndpoint,
  ExtractedEnumInfo,
  ExtractedServiceInfo,
} from '../types';

/**
 * Joins a Spring class-level `@RequestMapping` base path with a method-level sub-path
 * into a single normalized leading-slash route path.
 */
function combineJavaPaths(base: string, sub: string): string {
  const b = base.trim().replace(/^\/+|\/+$/g, '');
  const s = sub.trim().replace(/^\/+|\/+$/g, '');
  if (!b && !s) return '/';
  if (!b) return `/${s}`;
  if (!s) return `/${b}`;
  return `/${b}/${s}`.replace(/\/+/g, '/');
}

/** Extracts all double-quoted string literals inside a Java annotation expression. */
function extractStringLiterals(text: string): string[] {
  const results: string[] = [];
  const re = /"([^"\\]*(?:\\.[^"\\]*)*)"/g;
  let match: RegExpExecArray | null;
  while ((match = re.exec(text)) !== null) {
    if (match[1] !== undefined) results.push(match[1]);
  }
  return results;
}

/**
 * Extracts string values bound to a named Java annotation attribute
 * (supporting both single literals `all = "a"` and array initializers `all = {"a", "b"}`).
 */
function extractNamedArgStrings(annotationArgs: string, argName: string): string[] {
  // Matches: all = {"a", "b"} or all = "a"
  const blockRe = new RegExp(`\\b${argName}\\s*=\\s*(\\{[^}]*\\}|"[^"]*")`, 's');
  const m = annotationArgs.match(blockRe);
  if (!m?.[1]) return [];
  return extractStringLiterals(m[1]);
}

/**
 * Resolves all route paths declared on a Spring mapping annotation (`value = ...`,
 * `path = ...`, or positional literal / array literal).
 */
function extractMappingPaths(annotationArgs: string): string[] {
  const trimmed = annotationArgs.trim();
  if (!trimmed) return [''];

  const valueNamed = extractNamedArgStrings(trimmed, 'value');
  if (valueNamed.length > 0) return valueNamed;

  const pathNamed = extractNamedArgStrings(trimmed, 'path');
  if (pathNamed.length > 0) return pathNamed;

  // Positional string or string array before any named param (e.g. "/list" or {"/a", "/b"})
  if (trimmed.startsWith('"') || trimmed.startsWith('{')) {
    const firstSegment = trimmed.split(',')[0] ?? trimmed;
    if (trimmed.startsWith('{')) {
      const endBrace = trimmed.indexOf('}');
      if (endBrace > 0) {
        return extractStringLiterals(trimmed.slice(0, endBrace + 1));
      }
    }
    const lits = extractStringLiterals(firstSegment);
    if (lits.length > 0) return lits;
  }

  return [''];
}

interface ParsedAnnotation {
  name: string;
  args: string;
}

/**
 * Parses a block of Java annotations (possibly multi-line with nested braces/parens)
 * immediately preceding a class or method declaration.
 */
function parseAnnotationsBlock(block: string): ParsedAnnotation[] {
  const annotations: ParsedAnnotation[] = [];
  let i = 0;
  const len = block.length;

  while (i < len) {
    if (block[i] !== '@') {
      i += 1;
      continue;
    }

    const nameStart = i + 1;
    let nameEnd = nameStart;
    while (nameEnd < len && /[A-Za-z0-9_.]/.test(block[nameEnd])) {
      nameEnd += 1;
    }
    const rawName = block.slice(nameStart, nameEnd);
    const simpleName = rawName.split('.').pop() ?? rawName;
    i = nameEnd;

    while (i < len && /\s/.test(block[i])) i += 1;

    let args = '';
    if (i < len && block[i] === '(') {
      let depth = 0;
      let inString = false;
      const argsStart = i + 1;
      while (i < len) {
        const ch = block[i];
        if (ch === '"' && block[i - 1] !== '\\') {
          inString = !inString;
        } else if (!inString) {
          if (ch === '(') depth += 1;
          else if (ch === ')') {
            depth -= 1;
            if (depth === 0) {
              args = block.slice(argsStart, i);
              i += 1;
              break;
            }
          }
        }
        i += 1;
      }
    }

    if (simpleName) {
      annotations.push({ name: simpleName, args });
    }
  }

  return annotations;
}

/** Structured output produced by {@link analyzeJavaFile} for a single `.java` file. */
export interface JavaAnalysisResult {
  apis: ExtractedApiEndpoint[];
  services: ExtractedServiceInfo[];
  enums: ExtractedEnumInfo[];
  tableEntityBindings: Array<{ className: string; tableName: string; filePath: string }>;
}

/**
 * Detects Spring path-variable placeholders (e.g. `{id}`, `{projectId:\\d+}`) and
 * wildcard segments inside a mapped endpoint URL.
 */
function extractJavaPathParams(routePath: string): string[] {
  const params: string[] = [];
  const re = /\{([^}]+)\}|\/(\*)/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(routePath)) !== null) {
    const raw = (m[1] ?? m[2] ?? '').split(':')[0]?.trim();
    if (raw && !params.includes(raw)) params.push(raw);
  }
  return params;
}

/** Maps Spring shorthand HTTP mapping annotation names to uppercase HTTP verbs. */
const SPRING_MAPPING_METHODS = new Map<string, string>([
  ['GetMapping', 'GET'],
  ['PostMapping', 'POST'],
  ['PutMapping', 'PUT'],
  ['DeleteMapping', 'DELETE'],
  ['PatchMapping', 'PATCH'],
]);

/**
 * Parses Java Spring Boot controllers, services, MyBatis/JPA entity bindings, and enums.
 * Extracts @RestController, @RequestMapping/@GetMapping/@PostMapping/@PutMapping/@DeleteMapping,
 * @RequirePermission (all/any/value), @LuiReadTool, and SQL table/view references.
 */
export function analyzeJavaFile(content: string, relPath: string): JavaAnalysisResult {
  const apis: ExtractedApiEndpoint[] = [];
  const services: ExtractedServiceInfo[] = [];
  const enums: ExtractedEnumInfo[] = [];
  const tableEntityBindings: Array<{ className: string; tableName: string; filePath: string }> = [];

  // Scan top-level and nested Java `enum` declarations (stripping comments first so
  // commented-out enum constants never pollute synthesized lifecycle state machines).
  const enumRe =
    /\b(?:public\s+|protected\s+|private\s+)?enum\s+([A-Za-z0-9_]+)\s*(?:implements[^{]*)?\{([\s\S]*?)(?:;|\n[ \t]*\})/g;
  let enumMatch: RegExpExecArray | null;
  while ((enumMatch = enumRe.exec(content)) !== null) {
    const enumName = enumMatch[1];
    const body = enumMatch[2]
      .replace(/\/\*[\s\S]*?\*\//g, '')
      .replace(/\/\/.*$/gm, '');
    const values: string[] = [];
    const constRe = /(?:^|,)\s*([A-Z][A-Z0-9_]{1,})\s*(?:\([^)]*\))?/g;
    let cm: RegExpExecArray | null;
    while ((cm = constRe.exec(body)) !== null) {
      if (cm[1]) values.push(cm[1]);
    }
    if (values.length > 0) {
      enums.push({
        name: enumName,
        language: 'java',
        filePath: relPath,
        values: Array.from(new Set(values)),
      });
    }
  }

  // Extract @TableName("...") or @Table(name = "...") entity bindings
  const tableAnnotMatch = content.match(
    /@(?:TableName|Table)\s*\([^)]*"([a-zA-Z0-9_]+)"[^)]*\)[\s\S]{0,200}?\bclass\s+([A-Za-z0-9_]+)/,
  );
  if (tableAnnotMatch?.[1] && tableAnnotMatch?.[2]) {
    tableEntityBindings.push({
      tableName: tableAnnotMatch[1],
      className: tableAnnotMatch[2],
      filePath: relPath,
    });
  }

  // Extract referenced SQL tables/views inside the file
  const tableRefs = new Set<string>();
  const sqlTableRe = /\b((?:t_fin|t_sys|v_ai)_[a-z0-9_]+)\b/g;
  let tMatch: RegExpExecArray | null;
  while ((tMatch = sqlTableRe.exec(content)) !== null) {
    if (tMatch[1]) tableRefs.add(tMatch[1]);
  }

  // Extract class declaration and its preceding annotations
  const classDeclRe =
    /((?:@[A-Za-z0-9_.]+(?:\s*\([\s\S]*?\))?\s*)+)\s*public\s+(?:final\s+)?class\s+([A-Za-z0-9_]+)/;
  const classMatch = content.match(classDeclRe);
  if (!classMatch) {
    return { apis, services, enums, tableEntityBindings };
  }

  const classAnnotations = parseAnnotationsBlock(classMatch[1]);
  const className = classMatch[2];
  const classAnnotationNames = new Set(classAnnotations.map((a) => a.name));

  // Extract injected service/mapper/repository dependencies
  const deps = new Set<string>();
  const fieldDepRe =
    /\bprivate\s+(?:final\s+)?([A-Z][A-Za-z0-9_]*(?:Service|Mapper|Repository|Client|Helper|Engine|Manager|Gateway))\s+[a-zA-Z0-9_]+\s*;/g;
  let depMatch: RegExpExecArray | null;
  while ((depMatch = fieldDepRe.exec(content)) !== null) {
    if (depMatch[1]) deps.add(depMatch[1]);
  }

  // Controller vs. Service routing:
  // - Classes without `@RestController`/`@Controller` are emitted as SERVICE nodes when
  //   annotated with `@Service`/`@Component` or following `*Service`/`*Mapper` naming.
  // - Controller classes inherit class-level `@RequestMapping`, `@RequirePermission`,
  //   and `@LuiReadTool` annotations onto every mapped handler method.
  const isController =
    classAnnotationNames.has('RestController') || classAnnotationNames.has('Controller');
  const isService =
    classAnnotationNames.has('Service') || classAnnotationNames.has('Component');

  if (!isController) {
    if (isService || className.endsWith('Service') || className.endsWith('Mapper')) {
      services.push({
        name: className,
        framework: 'spring',
        filePath: relPath,
        dependencies: Array.from(deps),
        tableReferences: Array.from(tableRefs),
        prismaModelsUsed: [],
      });
    }
    return { apis, services, enums, tableEntityBindings };
  }

  // Determine class-level base path(s) and class-level permissions
  const classReqMapping = classAnnotations.find((a) => a.name === 'RequestMapping');
  const basePaths = classReqMapping ? extractMappingPaths(classReqMapping.args) : [''];

  const classPermsAll: string[] = [];
  const classPermsAny: string[] = [];
  let classLuiReadTool = classAnnotationNames.has('LuiReadTool');

  for (const ann of classAnnotations) {
    if (ann.name === 'RequirePermission') {
      classPermsAll.push(...extractNamedArgStrings(ann.args, 'all'));
      classPermsAny.push(...extractNamedArgStrings(ann.args, 'any'));
      const valPerms = extractNamedArgStrings(ann.args, 'value');
      if (valPerms.length > 0) classPermsAll.push(...valPerms);
      if (
        !ann.args.includes('all') &&
        !ann.args.includes('any') &&
        !ann.args.includes('value')
      ) {
        classPermsAll.push(...extractStringLiterals(ann.args));
      }
    }
  }

  // Locate body inside the class
  const classStartIndex = (classMatch.index ?? 0) + classMatch[0].length;
  const classBody = content.slice(classStartIndex);

  // Match annotated public/package-private controller methods
  const methodBlockRe =
    /((?:@[A-Za-z0-9_.]+(?:\s*\([\s\S]*?\))?\s*)+)\s*(?:public|protected)\s+[\w<>?[\],\s]+?\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(([^)]*)\)/g;
  let mMatch: RegExpExecArray | null;
  while ((mMatch = methodBlockRe.exec(classBody)) !== null) {
    const annBlock = mMatch[1];
    const methodName = mMatch[2];
    const paramsRaw = mMatch[3] ?? '';

    // Skip constructor-like false positives
    if (methodName === className) continue;

    const methodAnns = parseAnnotationsBlock(annBlock);
    const mappings: Array<{ httpMethod: string; subPath: string }> = [];
    const permsAll = [...classPermsAll];
    const permsAny = [...classPermsAny];
    let luiReadTool = classLuiReadTool;
    const guards: string[] = [];

    for (const ann of methodAnns) {
      const mapped = SPRING_MAPPING_METHODS.get(ann.name);
      if (mapped) {
        for (const subPath of extractMappingPaths(ann.args)) {
          mappings.push({ httpMethod: mapped, subPath });
        }
      } else if (ann.name === 'RequestMapping') {
        const methodMatch = ann.args.match(/RequestMethod\.(GET|POST|PUT|DELETE|PATCH)/);
        const httpMethod = methodMatch?.[1] ?? 'POST';
        for (const subPath of extractMappingPaths(ann.args)) {
          mappings.push({ httpMethod, subPath });
        }
      } else if (ann.name === 'RequirePermission') {
        permsAll.push(...extractNamedArgStrings(ann.args, 'all'));
        permsAny.push(...extractNamedArgStrings(ann.args, 'any'));
        const valPerms = extractNamedArgStrings(ann.args, 'value');
        if (valPerms.length > 0) permsAll.push(...valPerms);
        if (
          !ann.args.includes('all') &&
          !ann.args.includes('any') &&
          !ann.args.includes('value')
        ) {
          permsAll.push(...extractStringLiterals(ann.args));
        }
        guards.push('RequirePermission');
      } else if (ann.name === 'LuiReadTool') {
        luiReadTool = true;
        guards.push('LuiReadTool');
      } else if (ann.name === 'PreAuthorize') {
        guards.push(`PreAuthorize(${ann.args.trim()})`);
      }
    }

    if (mappings.length === 0) continue;

    // Extract parameter names from method signature
    const parameters = paramsRaw
      .split(',')
      .map((p) => p.trim().split(/\s+/).pop() ?? '')
      .filter((p) => /^[a-zA-Z_][a-zA-Z0-9_]*$/.test(p));

    for (const basePath of basePaths) {
      for (const { httpMethod, subPath } of mappings) {
        const cleanMethod = httpMethod.trim().toUpperCase();
        const fullPath = combineJavaPaths(basePath, subPath);
        const pathParams = extractJavaPathParams(fullPath);
        apis.push({
          method: cleanMethod,
          path: fullPath,
          fullKey: `${cleanMethod}:${fullPath}`,
          controllerName: className,
          handlerName: methodName,
          framework: 'spring',
          filePath: relPath,
          guards: Array.from(new Set(guards)),
          permissionsAll: Array.from(new Set(permsAll)),
          permissionsAny: Array.from(new Set(permsAny)),
          luiReadTool,
          serviceDependencies: Array.from(deps),
          tableReferences: Array.from(tableRefs),
          summary: `${className}.${methodName}`,
          parameters,
          hasPathParams: pathParams.length > 0,
          pathParams,
        });
      }
    }
  }

  return { apis, services, enums, tableEntityBindings };
}

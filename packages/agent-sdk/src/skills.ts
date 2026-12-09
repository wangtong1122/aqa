/**
 * File-backed QA skill bundle discovery, Zod validation, and in-memory registry.
 * Decouples domain testing playbooks (`manifest.json`, `SKILL.md`, and prompt/DSL
 * `templates/`) from agent TypeScript code so QA methodologies can be versioned,
 * audited, and extended across roles without recompiling specialist agents.
 */
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { z } from 'zod';
import { AgentRoleSchema, type AgentRole } from './roles';

/**
 * Zod schema validating each skill directory's `manifest.json`.
 * Validating `applicableRoles` against {@link AgentRoleSchema} fails fast at load
 * time if a skill manifest references an unknown or misspelled role.
 */
export const SkillManifestSchema = z.object({
  id: z.string().min(1),
  name: z.string().min(1),
  version: z.string().default('1.0.0'),
  description: z.string().min(1),
  applicableRoles: z.array(AgentRoleSchema).default([]),
  strategies: z.array(z.string()).default([]),
  oracleLayers: z.array(z.string()).default([]),
  checklist: z.array(z.string()).default([]),
  tags: z.array(z.string()).default([]),
});

/** Validated metadata parsed from a skill's `manifest.json`. */
export type SkillManifest = z.infer<typeof SkillManifestSchema>;

/**
 * Hydrated skill bundle combining validated manifest metadata with its optional
 * `SKILL.md` playbook prose and any reusable files under `templates/`.
 */
export interface SkillBundle extends SkillManifest {
  /** Full UTF-8 contents of `SKILL.md` (empty string when omitted). */
  markdown: string;
  /** Map of template filename to UTF-8 content loaded from `<skillDir>/templates/`. */
  templates: Record<string, string>;
  /** Absolute or resolved filesystem path of the loaded skill directory. */
  directory: string;
}

/**
 * Locates the workspace `skills/` directory across common monorepo execution contexts.
 * Probes paths relative to both `startDir` (`process.cwd()`) and `__dirname` so callers
 * running from the repo root, a nested `packages/*` or `apps/*` directory, or compiled
 * `dist/` output resolve the shared 7-skill catalog without manual configuration.
 * @param startDir Base working directory to search from (defaults to `process.cwd()`).
 * @returns Path to the first existing `skills` directory, or `resolve(startDir, 'skills')`.
 */
export function resolveDefaultSkillsDir(startDir: string = process.cwd()): string {
  // Probe workspace root, nested package/app depths, and compiled dist/ relative locations.
  const candidates = [
    resolve(startDir, 'skills'),
    resolve(startDir, '../../skills'),
    resolve(startDir, '../../../skills'),
    resolve(__dirname, '../../../skills'),
    resolve(__dirname, '../../../../skills'),
  ];
  for (const dir of candidates) {
    if (existsSync(dir) && statSync(dir).isDirectory()) {
      return dir;
    }
  }
  return resolve(startDir, 'skills');
}

/**
 * Loads and validates a single skill bundle directory from disk.
 * Requires `manifest.json` (validated via {@link SkillManifestSchema}), while
 * `SKILL.md` and `templates/` are optional. Template entries are sorted lexicographically
 * so downstream prompt assembly remains deterministic across filesystems.
 * @param skillDir Path to a single skill directory containing `manifest.json`.
 * @returns Validated {@link SkillBundle} ready for registration.
 * @throws {Error} When `manifest.json` is missing, malformed JSON, or fails schema validation.
 */
export function loadSkillBundle(skillDir: string): SkillBundle {
  const manifestPath = join(skillDir, 'manifest.json');
  const skillMdPath = join(skillDir, 'SKILL.md');

  if (!existsSync(manifestPath)) {
    throw new Error(`Skill manifest not found: ${manifestPath}`);
  }

  const rawManifest = JSON.parse(readFileSync(manifestPath, 'utf-8'));
  const manifest = SkillManifestSchema.parse(rawManifest);
  const markdown = existsSync(skillMdPath) ? readFileSync(skillMdPath, 'utf-8') : '';

  const templates: Record<string, string> = {};
  const templatesDir = join(skillDir, 'templates');
  if (existsSync(templatesDir) && statSync(templatesDir).isDirectory()) {
    // Sort filenames to keep template insertion order identical across OS directory iterators.
    for (const file of readdirSync(templatesDir).sort()) {
      const fullPath = join(templatesDir, file);
      if (statSync(fullPath).isFile()) {
        templates[file] = readFileSync(fullPath, 'utf-8');
      }
    }
  }

  return {
    ...manifest,
    markdown,
    templates,
    directory: skillDir,
  };
}

/**
 * Scans a skills root directory and loads every subdirectory containing a `manifest.json`.
 * Returns an empty array when the directory is absent so lightweight/embedded test harnesses
 * can boot without mounting filesystem skill catalogs.
 * @param skillsRootDir Optional override directory; defaults to {@link resolveDefaultSkillsDir}.
 * @returns Deterministically ordered array of validated {@link SkillBundle} objects.
 */
export function loadAllSkills(skillsRootDir?: string): SkillBundle[] {
  const root = skillsRootDir ?? resolveDefaultSkillsDir();
  if (!existsSync(root) || !statSync(root).isDirectory()) {
    return [];
  }

  const bundles: SkillBundle[] = [];
  // Sort directory names and require `manifest.json` so non-skill helper folders are ignored cleanly.
  for (const entry of readdirSync(root).sort()) {
    const dir = join(root, entry);
    if (statSync(dir).isDirectory() && existsSync(join(dir, 'manifest.json'))) {
      bundles.push(loadSkillBundle(dir));
    }
  }
  return bundles;
}

/**
 * In-memory catalog of loaded {@link SkillBundle} definitions indexed by `skill.id`.
 * Shared via {@link AgentExecutionContext} so all 13 specialist agents read parsed
 * skill manifests once per runtime rather than re-reading disk on each invocation.
 */
export class SkillRegistry {
  private readonly skills = new Map<string, SkillBundle>();

  /**
   * Registers or overwrites a skill bundle keyed by its manifest `id`.
   * @param skill Hydrated skill bundle to store.
   */
  public register(skill: SkillBundle): void {
    this.skills.set(skill.id, skill);
  }

  /**
   * Bulk-loads all valid skill bundles from `skillsRootDir` (or default root) into the registry.
   * @param skillsRootDir Optional filesystem root containing skill subdirectories.
   * @returns Array of skill bundles loaded and registered during this call.
   */
  public loadFromDirectory(skillsRootDir?: string): SkillBundle[] {
    const loaded = loadAllSkills(skillsRootDir);
    for (const skill of loaded) {
      this.register(skill);
    }
    return loaded;
  }

  /**
   * Looks up a registered skill bundle by its manifest identifier.
   * @param id Unique skill identifier (e.g., `'permission-testing'`).
   * @returns Matching {@link SkillBundle}, or `undefined` if not loaded.
   */
  public get(id: string): SkillBundle | undefined {
    return this.skills.get(id);
  }

  /**
   * Returns all registered skill bundles in insertion order.
   * @returns Snapshot array of loaded {@link SkillBundle} items.
   */
  public list(): SkillBundle[] {
    return Array.from(this.skills.values());
  }

  /**
   * Finds all registered skill bundles whose `applicableRoles` include `role`.
   * Allows new skill bundles to target specific agents declaratively via `manifest.json`.
   * @param role Logical agent role querying for applicable playbooks.
   * @returns Array of matching {@link SkillBundle} objects.
   */
  public findForRole(role: AgentRole): SkillBundle[] {
    return this.list().filter((s) => s.applicableRoles.includes(role));
  }
}

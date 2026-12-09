import { Injectable, NotFoundException } from '@nestjs/common';
import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { prisma, type Prisma } from '@aqa/database';
import {
  parseTargetProfile,
  serializeTargetProfileToYaml,
  type TargetProfile,
} from '@aqa/shared-types';

/**
 * Payload accepted by `POST /api/v1/projects` supporting four onboarding modes:
 * local `profilePath` YAML file, inline `profileYaml`, structured `profileJson`,
 * or minimal quick-start fields (`name`, `repoPath`, `baseUrl`, `apiBaseUrl`).
 */
export interface CreateProjectDto {
  name?: string;
  slug?: string;
  description?: string;
  domain?: string;
  profileYaml?: string;
  profileJson?: unknown;
  profilePath?: string;
  repoPath?: string;
  baseUrl?: string;
  apiBaseUrl?: string;
  tags?: string[];
}

/**
 * Normalizes a human project title into a URL-safe, unique slug capped at 60 chars.
 */
function slugify(input: string): string {
  return (
    input
      .toLowerCase()
      .replace(/[^a-z0-9-_]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 60) || `project-${Date.now()}`
  );
}

/**
 * Owns Target Project lookup, declarative `TargetProfile` YAML/JSON hydration,
 * and idempotent Project/Repository/Environment persistence so the rest of the
 * platform remains 100% target-agnostic.
 */
@Injectable()
export class ProjectProfileService {
  /**
   * Resolves a project by either CUID primary key or human-readable `slug`,
   * eagerly loading repositories, environments, and the 5 latest versions.
   */
  public async resolveProject(idOrSlug: string) {
    const project = await prisma.project.findFirst({
      where: { OR: [{ id: idOrSlug }, { slug: idOrSlug }] },
      include: {
        repositories: true,
        environments: true,
        versions: { orderBy: { createdAt: 'desc' }, take: 5 },
      },
    });
    if (!project) {
      throw new NotFoundException(`Project '${idOrSlug}' not found`);
    }
    return project;
  }

  /**
   * Extracts a validated `TargetProfile` from a Prisma `Project` record.
   * Preference order: parsed `profileJson` -> raw `profileYaml` -> synthesized
   * fallback derived from relational `repositories` and `environments` rows.
   */
  public extractTargetProfile(project: {
    name: string;
    slug: string;
    description?: string | null;
    domain?: string | null;
    profileYaml?: string | null;
    profileJson?: unknown;
    repositories?: Array<{
      name: string;
      localPath: string;
      branch: string;
      language?: string | null;
      framework?: string | null;
      scanPathsJson?: unknown;
      excludePathsJson?: unknown;
    }>;
    environments?: Array<{
      name: string;
      description?: string | null;
      baseUrl?: string | null;
      apiBaseUrl?: string | null;
      readOnly: boolean;
      headersJson?: unknown;
      variablesJson?: unknown;
    }>;
  }): TargetProfile {
    if (project.profileJson && typeof project.profileJson === 'object') {
      try {
        return parseTargetProfile(project.profileJson);
      } catch {
        // Fall through to profileYaml if stored JSON predates schema additions
      }
    }
    if (project.profileYaml) {
      try {
        return parseTargetProfile(project.profileYaml);
      } catch {
        // Fall through to relational synthesis below
      }
    }
    return parseTargetProfile({
      version: '1.0',
      project: {
        name: project.name,
        slug: project.slug,
        description: project.description ?? undefined,
        domain: project.domain ?? undefined,
      },
      repositories: (project.repositories ?? []).map((r) => ({
        name: r.name,
        localPath: r.localPath,
        branch: r.branch,
        language: r.language ?? undefined,
        framework: r.framework ?? undefined,
        scanPaths: Array.isArray(r.scanPathsJson)
          ? r.scanPathsJson.filter((v): v is string => typeof v === 'string')
          : ['src'],
        excludePaths: Array.isArray(r.excludePathsJson)
          ? r.excludePathsJson.filter((v): v is string => typeof v === 'string')
          : ['node_modules', 'dist', '.git', 'qaq', 'target', '.codegraph'],
      })),
      environments: (project.environments ?? []).map((e) => ({
        name: e.name,
        description: e.description ?? undefined,
        baseUrl: e.baseUrl ?? undefined,
        apiBaseUrl: e.apiBaseUrl ?? undefined,
        readOnly: e.readOnly,
        headers:
          e.headersJson && typeof e.headersJson === 'object'
            ? (e.headersJson as Record<string, string>)
            : {},
        variables:
          e.variablesJson && typeof e.variablesJson === 'object'
            ? (e.variablesJson as Record<string, unknown>)
            : {},
      })),
    });
  }

  /**
   * Idempotently upserts a `Project` together with all declared `Repository`
   * and `Environment` entries (including actor auth strategies and read-only DB
   * oracle configurations) from a validated `TargetProfile`.
   */
  public async upsertFromProfile(profile: TargetProfile, rawYaml?: string) {
    const yamlStr = rawYaml ?? serializeTargetProfileToYaml(profile);
    const project = await prisma.project.upsert({
      where: { slug: profile.project.slug },
      create: {
        slug: profile.project.slug,
        name: profile.project.name,
        description: profile.project.description,
        domain: profile.project.domain,
        profileYaml: yamlStr,
        profileJson: profile as unknown as Prisma.InputJsonValue,
        tagsJson: profile.project.tags as unknown as Prisma.InputJsonValue,
      },
      update: {
        name: profile.project.name,
        description: profile.project.description,
        domain: profile.project.domain,
        profileYaml: yamlStr,
        profileJson: profile as unknown as Prisma.InputJsonValue,
        tagsJson: profile.project.tags as unknown as Prisma.InputJsonValue,
        version: { increment: 1 },
      },
    });

    for (const repo of profile.repositories) {
      await prisma.repository.upsert({
        where: { projectId_name: { projectId: project.id, name: repo.name } },
        create: {
          projectId: project.id,
          name: repo.name,
          localPath: repo.localPath,
          remoteUrl: repo.remoteUrl,
          branch: repo.branch,
          language: repo.language,
          framework: repo.framework,
          scanPathsJson: repo.scanPaths as unknown as Prisma.InputJsonValue,
          excludePathsJson: repo.excludePaths as unknown as Prisma.InputJsonValue,
        },
        update: {
          localPath: repo.localPath,
          remoteUrl: repo.remoteUrl,
          branch: repo.branch,
          language: repo.language,
          framework: repo.framework,
          scanPathsJson: repo.scanPaths as unknown as Prisma.InputJsonValue,
          excludePathsJson: repo.excludePaths as unknown as Prisma.InputJsonValue,
          version: { increment: 1 },
        },
      });
    }

    const dbConfig = profile.databases as unknown as Prisma.InputJsonValue;
    const authConfig = profile.actors as unknown as Prisma.InputJsonValue;

    // Synthesize a default environment from top-level endpoints when none explicitly declared
    const envs =
      profile.environments.length > 0
        ? profile.environments
        : [
            {
              name: 'default',
              description: 'Default target environment',
              baseUrl: profile.endpoints.find((e) => e.kind === 'web')?.baseUrl,
              apiBaseUrl: profile.endpoints.find((e) => e.kind === 'api')?.baseUrl,
              readOnly: !profile.policies.allowMutations,
              headers: {},
              variables: {},
            },
          ];

    for (const env of envs) {
      await prisma.environment.upsert({
        where: { projectId_name: { projectId: project.id, name: env.name } },
        create: {
          projectId: project.id,
          name: env.name,
          description: env.description,
          baseUrl: env.baseUrl,
          apiBaseUrl: env.apiBaseUrl,
          readOnly: env.readOnly,
          headersJson: env.headers as unknown as Prisma.InputJsonValue,
          variablesJson: env.variables as unknown as Prisma.InputJsonValue,
          authConfigJson: authConfig,
          dbConfigJson: dbConfig,
        },
        update: {
          description: env.description,
          baseUrl: env.baseUrl,
          apiBaseUrl: env.apiBaseUrl,
          readOnly: env.readOnly,
          headersJson: env.headers as unknown as Prisma.InputJsonValue,
          variablesJson: env.variables as unknown as Prisma.InputJsonValue,
          authConfigJson: authConfig,
          dbConfigJson: dbConfig,
          version: { increment: 1 },
        },
      });
    }

    return prisma.project.findUniqueOrThrow({
      where: { id: project.id },
      include: { repositories: true, environments: true },
    });
  }

  /**
   * Entry point for project onboarding: resolves file path, inline YAML, JSON,
   * or quick-start DTO into a validated `TargetProfile` and persists it.
   */
  public async createProject(dto: CreateProjectDto) {
    if (dto.profilePath) {
      const absPath = resolve(dto.profilePath);
      if (!existsSync(absPath)) {
        throw new NotFoundException(`Target profile file not found: ${absPath}`);
      }
      const rawYaml = readFileSync(absPath, 'utf-8');
      const profile = parseTargetProfile(rawYaml);
      return this.upsertFromProfile(profile, rawYaml);
    }

    if (dto.profileYaml) {
      const profile = parseTargetProfile(dto.profileYaml);
      return this.upsertFromProfile(profile, dto.profileYaml);
    }

    if (dto.profileJson) {
      const profile = parseTargetProfile(dto.profileJson);
      return this.upsertFromProfile(profile);
    }

    const name = (dto.name ?? 'Untitled QA Project').trim();
    const slug = dto.slug ? slugify(dto.slug) : slugify(name);
    const profile = parseTargetProfile({
      version: '1.0',
      project: {
        name,
        slug,
        description: dto.description,
        domain: dto.domain,
        tags: dto.tags ?? [],
      },
      repositories: dto.repoPath
        ? [
            {
              name: `${slug}-repo`,
              localPath: dto.repoPath,
              branch: 'main',
              scanPaths: ['.'],
              excludePaths: ['node_modules', '.git', 'dist', 'target', 'qaq', '.codegraph'],
            },
          ]
        : [],
      environments:
        dto.baseUrl || dto.apiBaseUrl
          ? [
              {
                name: 'default',
                baseUrl: dto.baseUrl,
                apiBaseUrl: dto.apiBaseUrl ?? dto.baseUrl,
                readOnly: true,
              },
            ]
          : [],
    });

    return this.upsertFromProfile(profile);
  }
}

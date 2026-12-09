/**
 * Standardized REST API response envelope returned by every NestJS controller
 * in `@aqa/platform-api` and unwrapped by Console Web / CLI clients.
 */
export interface ApiEnvelope<T = unknown> {
  /** Indicates whether the request completed without application-level failure. */
  success: boolean;
  /** Typed payload present when {@link success} is `true`. */
  data?: T;
  /** Human-readable error description present when {@link success} is `false`. */
  error?: string;
  /** Optional pagination, request timing, or trace metadata. */
  meta?: Record<string, unknown>;
}

/**
 * Wraps a successful payload in the canonical `{ success: true, data, meta? }` envelope.
 */
export function createSuccessEnvelope<T>(
  data: T,
  meta?: Record<string, unknown>
): ApiEnvelope<T> {
  return meta ? { success: true, data, meta } : { success: true, data };
}

/**
 * Wraps a failure message in the canonical `{ success: false, error, meta? }` envelope.
 */
export function createErrorEnvelope<T = never>(
  error: string,
  meta?: Record<string, unknown>
): ApiEnvelope<T> {
  return meta ? { success: false, error, meta } : { success: false, error };
}

/**
 * Generic paginated list container used across list endpoints (defects, runs, test cases).
 */
export interface PaginatedResult<T> {
  items: T[];
  total: number;
  page: number;
  pageSize: number;
}

/** Fixed dimensionality of deterministic feature-hashed embeddings persisted in `KnowledgeNode.embedding`. */
export const EMBEDDING_DIMENSIONS = 64 as const;

/** Standard 32-bit FNV-1a offset basis and prime used for dual-seed signed feature hashing. */
const FNV_OFFSET_BASIS = 0x811c9dc5;
const FNV_PRIME = 0x01000193;

/** Computes an unsigned 32-bit FNV-1a hash with an optional XOR seed for independent hash projections. */
function fnv1aHash(input: string, seed = 0): number {
  let hash = (FNV_OFFSET_BASIS ^ seed) >>> 0;
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, FNV_PRIME) >>> 0;
  }
  return hash >>> 0;
}

/**
 * Splits identifier strings (camelCase, PascalCase, snake_case, paths) and
 * CJK sequences into normalized feature tokens + character n-grams.
 */
export function extractTextFeatures(text: string): Array<{ feature: string; weight: number }> {
  if (!text || !text.trim()) {
    return [];
  }

  const features: Array<{ feature: string; weight: number }> = [];

  // Split camelCase / PascalCase boundaries before lowercasing
  const spaced = text
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2')
    .toLowerCase();

  // Extract ASCII/alphanumeric words
  const asciiWords = spaced.match(/[a-z0-9]+/g) ?? [];
  for (const word of asciiWords) {
    if (word.length === 0) continue;
    // Full word token gets higher weight than trigrams
    features.push({ feature: `w:${word}`, weight: 2.0 });

    // Character trigrams with boundary markers for fuzzy/morphological similarity
    if (word.length >= 2) {
      const padded = `^${word}$`;
      for (let i = 0; i <= padded.length - 3; i += 1) {
        features.push({ feature: `g3:${padded.slice(i, i + 3)}`, weight: 1.0 });
      }
    }
  }

  // Word bigrams for phrase semantics
  for (let i = 0; i < asciiWords.length - 1; i += 1) {
    features.push({
      feature: `wb:${asciiWords[i]}_${asciiWords[i + 1]}`,
      weight: 1.5,
    });
  }

  // Extract CJK sequences (Chinese/Japanese/Korean) as unigrams, bigrams, trigrams
  const cjkRuns = text.match(/[\u4e00-\u9fff]+/g) ?? [];
  for (const run of cjkRuns) {
    for (let i = 0; i < run.length; i += 1) {
      features.push({ feature: `c1:${run[i]}`, weight: 1.2 });
      if (i + 1 < run.length) {
        features.push({ feature: `c2:${run.slice(i, i + 2)}`, weight: 2.0 });
      }
      if (i + 2 < run.length) {
        features.push({ feature: `c3:${run.slice(i, i + 3)}`, weight: 1.5 });
      }
    }
  }

  return features;
}

/**
 * Computes a deterministic L2-normalized 64-dimensional embedding vector using
 * Weinberger-style signed feature hashing (`h1 % d` bucket index, `h2 & 1` +/- sign)
 * over normalized ASCII words, trigrams, word bigrams, and CJK character n-grams.
 *
 * Offline-first invariant: works deterministically with zero external LLM/API latency,
 * enabling instant semantic search in air-gapped or local CI environments.
 */
export function computeTextEmbedding(
  text: string,
  dimensions: number = EMBEDDING_DIMENSIONS,
): number[] {
  const vec = new Array<number>(dimensions).fill(0);
  const features = extractTextFeatures(text);

  if (features.length === 0) {
    return vec;
  }

  for (const { feature, weight } of features) {
    const h1 = fnv1aHash(feature, 0x9e3779b9);
    const h2 = fnv1aHash(feature, 0x85ebca6b);
    const index = h1 % dimensions;
    const sign = (h2 & 1) === 0 ? 1 : -1;
    vec[index] += sign * weight;
  }

  let normSq = 0;
  for (let i = 0; i < dimensions; i += 1) {
    normSq += vec[i] * vec[i];
  }

  if (normSq <= 0) {
    return vec;
  }

  const norm = Math.sqrt(normSq);
  return vec.map((v) => Number((v / norm).toFixed(6)));
}

/**
 * Computes cosine similarity between two numeric vectors.
 * Returns 0 when either vector has zero norm or empty length.
 */
export function cosineSimilarity(a: readonly number[], b: readonly number[]): number {
  const len = Math.min(a.length, b.length);
  if (len === 0) return 0;

  let dot = 0;
  let normA = 0;
  let normB = 0;

  for (let i = 0; i < len; i += 1) {
    const av = a[i];
    const bv = b[i];
    dot += av * bv;
    normA += av * av;
    normB += bv * bv;
  }

  if (normA <= 0 || normB <= 0) {
    return 0;
  }

  return dot / (Math.sqrt(normA) * Math.sqrt(normB));
}

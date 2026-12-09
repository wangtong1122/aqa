/**
 * Authenticated secret encryption and API key masking utilities for `@aqa/model-gateway`.
 * Protects persisted LLM API keys at rest using Node.js native AES-256-GCM with
 * `scryptSync` key derivation and per-record random 96-bit initialization vectors,
 * ensuring plaintext provider credentials are never written to PostgreSQL or logs.
 */
import {
  createCipheriv,
  createDecipheriv,
  createHash,
  randomBytes,
  scryptSync,
} from 'node:crypto';
import os from 'node:os';

/** Envelope version prefix enabling future algorithm/KDF rotation without breaking stored rows. */
const ENVELOPE_VERSION = 'v1';

/** Authenticated symmetric cipher algorithm mandated for credential storage at rest. */
const CIPHER_ALGORITHM = 'aes-256-gcm';

/** NIST SP 800-38D recommended 96-bit (12-byte) IV length for AES-GCM. */
const IV_BYTE_LENGTH = 12;

/** Standard 128-bit (16-byte) GCM authentication tag length for tamper detection. */
const AUTH_TAG_BYTE_LENGTH = 16;

/** Derived 256-bit (32-byte) key length required by AES-256-GCM. */
const KEY_BYTE_LENGTH = 32;

/** Public KDF domain-separation tag (non-secret namespace identifier). */
const KDF_DOMAIN_TAG = '@aqa/model-gateway:kdf:v1';

/** Strict lowercase/uppercase hexadecimal validation pattern for envelope segments. */
const HEX_PATTERN = /^[0-9a-fA-F]+$/;

/**
 * Derives a 32-byte AES-256 key via `scryptSync`.
 * Resolution precedence:
 * 1. Explicit `masterKey` parameter (if non-empty).
 * 2. `process.env.AQA_MODEL_SECRET_KEY` environment variable (if non-empty).
 * 3. Deterministic local fallback derived from `process.env.DATABASE_URL` combined
 *    with local host identity (`hostname`, `homedir`, `platform`, `arch`) so no
 *    hardcoded literal key material ever exists in source code.
 * @param masterKey Optional explicit caller-supplied key passphrase.
 * @returns 32-byte derived symmetric key buffer.
 */
function deriveAes256Key(masterKey?: string): Buffer {
  const configuredMaterial = (
    masterKey ??
    process.env.AQA_MODEL_SECRET_KEY ??
    ''
  ).trim();

  if (configuredMaterial.length > 0) {
    // Derive a fixed non-secret domain salt so explicit master keys remain portable across hosts.
    const domainSalt = createHash('sha256').update(KDF_DOMAIN_TAG).digest();
    return scryptSync(configuredMaterial, domainSalt, KEY_BYTE_LENGTH);
  }

  // Combine runtime database DSN with stable host attributes to avoid any literal fallback key.
  const dbUrl = (process.env.DATABASE_URL ?? '').trim();
  const hostIdentity = [
    os.hostname(),
    os.homedir(),
    os.platform(),
    os.arch(),
  ].join('|');

  const localSeed = createHash('sha256')
    .update(dbUrl)
    .update('\0')
    .update(hostIdentity)
    .digest('hex');

  const hostSalt = createHash('sha256')
    .update(hostIdentity)
    .update('\0')
    .update(KDF_DOMAIN_TAG)
    .digest();

  return scryptSync(localSeed, hostSalt, KEY_BYTE_LENGTH);
}

/**
 * Checks whether a stored string matches the `v1:<ivHex>:<authTagHex>:<cipherHex>`
 * encrypted secret envelope format produced by {@link encryptModelSecret}.
 * @param value Candidate string to inspect.
 * @returns `true` when `value` has valid envelope version and hex segment lengths.
 */
export function isEncryptedModelSecret(value?: string | null): boolean {
  if (!value) {
    return false;
  }
  const parts = value.trim().split(':');
  if (parts.length !== 4) {
    return false;
  }
  const [version, ivHex, authTagHex, cipherHex] = parts;
  if (version !== ENVELOPE_VERSION) {
    return false;
  }
  if (ivHex.length !== IV_BYTE_LENGTH * 2 || !HEX_PATTERN.test(ivHex)) {
    return false;
  }
  if (authTagHex.length !== AUTH_TAG_BYTE_LENGTH * 2 || !HEX_PATTERN.test(authTagHex)) {
    return false;
  }
  return cipherHex.length % 2 === 0 && (cipherHex.length === 0 || HEX_PATTERN.test(cipherHex));
}

/**
 * Encrypts a plaintext API key or secret using AES-256-GCM with a freshly generated
 * 12-byte random IV and returns a versioned envelope `v1:<ivHex>:<authTagHex>:<cipherHex>`.
 * Returns an empty string when `plaintext` is empty so optional unauthenticated gateways
 * (such as local Ollama) do not persist synthetic ciphertext.
 * @param plaintext Raw API key or secret string to protect.
 * @param masterKey Optional explicit key material overriding `AQA_MODEL_SECRET_KEY`.
 * @returns Versioned AES-256-GCM ciphertext envelope, or `""` for empty input.
 */
export function encryptModelSecret(plaintext: string, masterKey?: string): string {
  if (!plaintext) {
    return '';
  }

  const key = deriveAes256Key(masterKey);
  const iv = randomBytes(IV_BYTE_LENGTH);
  const cipher = createCipheriv(CIPHER_ALGORITHM, key, iv, {
    authTagLength: AUTH_TAG_BYTE_LENGTH,
  });

  // Encrypt UTF-8 payload and capture the 16-byte GCM authentication tag.
  const encrypted = Buffer.concat([
    cipher.update(plaintext, 'utf8'),
    cipher.final(),
  ]);
  const authTag = cipher.getAuthTag();

  return [
    ENVELOPE_VERSION,
    iv.toString('hex'),
    authTag.toString('hex'),
    encrypted.toString('hex'),
  ].join(':');
}

/**
 * Decrypts a versioned `v1:<ivHex>:<authTagHex>:<cipherHex>` secret envelope produced
 * by {@link encryptModelSecret} and verifies GCM integrity before returning plaintext.
 * @param encoded Encrypted secret envelope string.
 * @param masterKey Optional explicit key material overriding `AQA_MODEL_SECRET_KEY`.
 * @returns Original plaintext secret, or `""` when `encoded` is empty/whitespace.
 * @throws {Error} When the envelope format is invalid, key mismatches, or ciphertext was tampered with.
 */
export function decryptModelSecret(encoded: string, masterKey?: string): string {
  const trimmed = (encoded ?? '').trim();
  if (!trimmed) {
    return '';
  }

  if (!isEncryptedModelSecret(trimmed)) {
    throw new Error(
      'Invalid encrypted model secret format: expected v1:<ivHex>:<authTagHex>:<cipherHex>'
    );
  }

  const [, ivHex, authTagHex, cipherHex] = trimmed.split(':');
  const key = deriveAes256Key(masterKey);
  const iv = Buffer.from(ivHex, 'hex');
  const authTag = Buffer.from(authTagHex, 'hex');
  const ciphertext = Buffer.from(cipherHex, 'hex');

  try {
    const decipher = createDecipheriv(CIPHER_ALGORITHM, key, iv, {
      authTagLength: AUTH_TAG_BYTE_LENGTH,
    });
    decipher.setAuthTag(authTag);

    const decrypted = Buffer.concat([
      decipher.update(ciphertext),
      decipher.final(),
    ]);
    return decrypted.toString('utf8');
  } catch {
    // Avoid echoing ciphertext or derived key fragments in diagnostic error messages.
    throw new Error(
      'Failed to decrypt model secret: authentication tag verification failed or key mismatch'
    );
  }
}

/**
 * Produces a display-safe masked preview of a raw API key for UI tables and audit logs.
 * Examples:
 * - `"sk-12345678909f2a"` -> `"sk-****9f2a"`
 * - `"short123"` (<= 8 chars) -> `"****"`
 * - `""` / `null` / `undefined` -> `""`
 * @param rawKey Optional raw API key string.
 * @returns Masked preview safe to return over REST APIs and render in Console Web.
 */
export function maskApiKey(rawKey?: string | null): string {
  const trimmed = (rawKey ?? '').trim();
  if (trimmed.length === 0) {
    return '';
  }
  // Short keys have too little entropy to reveal prefix/suffix characters safely.
  if (trimmed.length <= 8) {
    return '****';
  }
  const prefix = trimmed.slice(0, 3);
  const suffix = trimmed.slice(-4);
  return `${prefix}****${suffix}`;
}

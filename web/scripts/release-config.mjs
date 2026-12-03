import { readFileSync } from 'node:fs';

const counterId = '114800673';

function literal(value, limit) {
  return typeof value === 'string' && value.trim() && value.length <= limit && !value.includes('\0');
}

function publicUrl(value) {
  if (!literal(value, 2048)) return false;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password;
  } catch {
    return false;
  }
}

function document(value) {
  if (!value || typeof value !== 'object' || Object.keys(value).length !== 1) return false;
  return literal(value.text, 50000) || publicUrl(value.url);
}

export function readReleaseConfig(file, mode, enableAnalytics = false) {
  if (mode !== 'preview' && mode !== 'production') throw Error('Invalid WEB_BUILD_MODE');
  const input = file ? JSON.parse(readFileSync(file, 'utf8')) : {};
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw Error('Invalid WISH_RELEASE_CONFIG');
  const checks = {
    operator: value => literal(value, 300),
    contactEmail: value => typeof value === 'string' && value.length <= 254 &&
      /^[A-Za-z0-9._+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$/.test(value),
    contactUrl: publicUrl,
    offer: document,
    privacy: document,
    consent: document,
    cookies: document,
    photoRules: document,
    mediaRetentionVerified: value => typeof value === 'boolean',
  };
  for (const [key, value] of Object.entries(input)) {
    if (!Object.hasOwn(checks, key) || !checks[key](value)) throw Error('Invalid release setting: ' + key);
  }
  if (mode === 'production' && !(input.operator && (input.contactEmail || input.contactUrl) && input.offer && input.privacy)) {
    throw Error('Production indexing is blocked: supply approved operator, contact, offer and privacy');
  }
  if (enableAnalytics && !(input.privacy && input.cookies)) {
    throw Error('Provide approved privacy and cookie documents to enable analytics');
  }
  if (input.mediaRetentionVerified && !(input.offer && input.privacy && input.photoRules)) {
    throw Error('Confirm the aligned offer, privacy and photo rules before claiming active media retention');
  }
  return { ...input, ...(enableAnalytics ? { metrikaCounterId: counterId } : {}) };
}

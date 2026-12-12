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
  const provided = file ? JSON.parse(readFileSync(file, 'utf8')) : {};
  const profile = mode === 'production'
    ? JSON.parse(readFileSync(new URL('../release/public-profile.json', import.meta.url), 'utf8')) : {};
  if (!provided || typeof provided !== 'object' || Array.isArray(provided)) throw Error('Invalid WISH_RELEASE_CONFIG');
  const input = { ...profile, ...provided };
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
    googleVerification: value => typeof value === 'string' && /^[A-Za-z0-9_-]{10,128}$/.test(value),
    yandexVerification: value => typeof value === 'string' && /^[a-fA-F0-9]{16}$/.test(value),
    videoPublicationDates: value => value && typeof value === 'object' && !Array.isArray(value) &&
      Object.entries(value).every(([id, date]) => ['animation-horizontal', 'mom', 'music', 'santa'].includes(id) &&
        typeof date === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(date) && Number.isFinite(Date.parse(date)) &&
        new Date(date).toISOString().slice(0, 10) === date),
    mediaRetentionVerified: value => typeof value === 'boolean',
    publicStats: value => typeof value === 'boolean',
    postcardWebOrders: value => typeof value === 'boolean',
  };
  for (const [key, value] of Object.entries(input)) {
    if (!Object.hasOwn(checks, key) || !checks[key](value)) throw Error('Invalid release setting: ' + key);
  }
  if (mode === 'production' && !(process.env.WISH_INDEXING_APPROVED === 'true' &&
      input.operator && (input.contactEmail || input.contactUrl) && input.offer && input.privacy)) {
    throw Error('Production indexing is blocked: approve public indexing and supply approved operator, contact, offer and privacy');
  }
  if (enableAnalytics && !(input.privacy && input.cookies)) {
    throw Error('Provide approved privacy and cookie documents to enable analytics');
  }
  if (input.publicStats && !(process.env.WISH_PUBLIC_STATS_APPROVED === 'true'
      && input.privacy?.text && input.cookies?.text)) {
    throw Error('Approve public statistics and supply the updated privacy and cookie texts');
  }
  if (input.mediaRetentionVerified && !(input.offer && input.privacy && input.photoRules)) {
    throw Error('Confirm the aligned offer, privacy and photo rules before claiming active media retention');
  }
  return { ...input, indexPublicSite: mode === 'production', ...(enableAnalytics ? { metrikaCounterId: counterId } : {}) };
}

export function storefrontRelease(mode = process.env.WEB_BUILD_MODE ?? 'preview') {
  return readReleaseConfig(process.env.WISH_RELEASE_CONFIG, mode, process.env.WISH_ENABLE_ANALYTICS === 'true');
}

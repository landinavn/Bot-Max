// Build machine only: validate a clean, approved production dist and package static files.
import fs from 'node:fs';
import path from 'node:path';
import {execFileSync, spawnSync} from 'node:child_process';
import {checkDist, distDigest, sha256} from './release-safety.mjs';
import {readReleaseConfig} from './release-config.mjs';
import {site} from '../src/config.ts';

const output = process.argv[2];
if (!output || !path.isAbsolute(output)) throw Error('Provide an absolute artifact directory');
const webRoot = process.cwd(), dist = path.join(webRoot, 'dist');
const git = (...args) => execFileSync('git', args, {cwd: webRoot, encoding: 'utf8'}).trim();
const checkout = git('rev-parse', '--show-toplevel');
const insideCheckout = name => name === checkout || name.startsWith(checkout + path.sep);
if (insideCheckout(path.resolve(output))) throw Error('Artifacts must be outside the checkout');
if (process.env.WEB_BUILD_MODE !== 'production' || !process.env.WISH_RELEASE_CONFIG) throw Error('Use production mode and the approved release configuration');
if (insideCheckout(fs.realpathSync(process.env.WISH_RELEASE_CONFIG))) throw Error('Keep the approved legal input outside Git');
const config = readReleaseConfig(process.env.WISH_RELEASE_CONFIG, 'production', process.env.WISH_ENABLE_ANALYTICS === 'true');
const releaseConfigSha256 = sha256(fs.readFileSync(process.env.WISH_RELEASE_CONFIG));
if (process.env.WISH_APPROVED_PUBLIC_CONFIG_SHA256 !== releaseConfigSha256) throw Error('Pin the exact owner-approved public configuration');
for (const key of ['offer','privacy','cookies','photoRules']) {
  if (!config[key]?.text) throw Error('Embed the approved public text: ' + key);
}
const profile = JSON.parse(fs.readFileSync(new URL('../release/public-profile.json', import.meta.url), 'utf8'));
if (config.yandexVerification !== profile.yandexVerification || config.googleVerification !== profile.googleVerification) throw Error('Release verification values do not match the owner profile');
if (config.metrikaCounterId !== '114800673') throw Error('Enable the approved consent-gated counter for this release');
if (site.webOrdering !== false) throw Error('Public Web checkout must remain disabled');
const tariffReviewBytes = fs.readFileSync(path.join(webRoot, '../docs/web-seo-tariff-review.json'));
const tariffReview = JSON.parse(tariffReviewBytes);
if (tariffReview.productionTariffsVerified !== true) throw Error('Complete the actual production tariff comparison before packaging');
if (git('status', '--porcelain', '--untracked-files=normal')) throw Error('Start packaging from a clean source checkout');
const commit = git('rev-parse', 'HEAD'), timestamp = git('show', '-s', '--format=%ct', 'HEAD');
const result = checkDist(webRoot, dist);
const receipt = JSON.parse(fs.readFileSync('.ssr/build-receipt.json', 'utf8'));
if (!receipt.sourceClean || receipt.sourceCommit !== commit || receipt.mode !== 'production'
    || receipt.releaseConfigSha256 !== releaseConfigSha256 || receipt.distSha256 !== distDigest(dist, result.files)) {
  throw Error('Rebuild this clean source commit with the pinned public configuration before packaging');
}
const publicPages = result.report.filter(r => r.indexed);
if (publicPages.length !== 18 || publicPages.filter(r => r.type === 'article').length !== 3) throw Error('Expected exactly 18 public pages including three articles');
const html = fs.readFileSync(path.join(dist, 'index.html'), 'utf8');
for (const [name, value] of [['yandex-verification', profile.yandexVerification], ['google-site-verification', profile.googleVerification]]) {
  if (!html.includes(`name="${name}" content="${value}"`)) throw Error('Missing verification: ' + name);
}
const tar = spawnSync('tar', ['--null', '--verbatim-files-from', '--sort=name', `--mtime=@${timestamp}`, '--owner=0', '--group=0', '--numeric-owner', '--mode=0644', '--format=ustar', '-C', dist, '-cf', '-', '-T', '-'], {input: result.files.join('\0') + '\0', maxBuffer: 128 * 1024 * 1024});
if (tar.status !== 0) throw Error('Static tar packaging failed');
const gzip = spawnSync('gzip', ['-n', '-9'], {input: tar.stdout, maxBuffer: 128 * 1024 * 1024});
if (gzip.status !== 0) throw Error('Static gzip packaging failed');
const archive = 'wish-app-production.tar.gz';
const files = result.files.map(file => {
  const data = fs.readFileSync(path.join(dist, file));
  return {file, bytes: data.length, sha256: sha256(data)};
});
const documents = Object.fromEntries(['offer','privacy','consent','cookies','photoRules'].filter(key => config[key]).map(key => [key, {
  representation: config[key].text ? 'text' : 'url',
  sha256: sha256(config[key].text ?? config[key].url),
}]));
const metadata = {
  schema: 1, sourceCommit: commit, mode: 'production', origin: site.origin,
  archive, archiveSha256: sha256(gzip.stdout), archiveBytes: gzip.stdout.length,
  unpackedBytes: result.bytes, distSha256: distDigest(dist, result.files),
  releaseConfigSha256,
  tariffReviewSha256: sha256(tariffReviewBytes),
  documents, publicRoutes: publicPages.map(r => r.route === '/' ? '/' : r.route + '/'),
  privateRoutes: result.report.filter(r => !r.indexed && r.type === 'private').map(r => r.route),
  verification: profile, webOrdering: false, files,
};
fs.mkdirSync(output, {recursive: true});
fs.writeFileSync(path.join(output, archive), gzip.stdout);
fs.writeFileSync(path.join(output, archive + '.sha256'), metadata.archiveSha256 + '  ' + archive + '\n');
const metadataBytes = JSON.stringify(metadata, null, 2) + '\n';
fs.writeFileSync(path.join(output, 'wish-app-production-metadata.json'), metadataBytes);
fs.writeFileSync(path.join(output, 'wish-app-production-metadata.json.sha256'), sha256(metadataBytes) + '  wish-app-production-metadata.json\n');
fs.writeFileSync(path.join(output, 'wish-app-production-files.txt'), files.map(f => f.file).join('\n') + '\n');
console.log(JSON.stringify({sourceCommit: commit, archiveSha256: metadata.archiveSha256, archiveBytes: metadata.archiveBytes, unpackedBytes: result.bytes, publicPages: publicPages.length, files: files.length}, null, 2));

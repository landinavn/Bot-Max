import fs from 'node:fs';
import path from 'node:path';
import {execFileSync} from 'node:child_process';
import {checkDist,distDigest,sha256} from './release-safety.mjs';
const result=checkDist(process.cwd());
const git=(...args)=>execFileSync('git',args,{encoding:'utf8'}).trim();
fs.mkdirSync('.ssr',{recursive:true});
const releaseConfigSha256 = process.env.WISH_RELEASE_CONFIG ? sha256(fs.readFileSync(process.env.WISH_RELEASE_CONFIG)) : null;
fs.writeFileSync('.ssr/build-receipt.json', JSON.stringify({
  sourceCommit: git('rev-parse','HEAD'),
  sourceClean: git('status','--porcelain','--untracked-files=normal','--','.') === '',
  mode: result.mode, releaseConfigSha256, distSha256: distDigest(path.resolve('dist'),result.files),
}, null, 2) + '\n');
fs.writeFileSync('.ssr/seo-report.json', JSON.stringify({mode: result.mode, routes: result.report}, null, 2) + '\n');
console.log(`${result.mode} checked: ${result.html} HTML files, ${result.media} media files, ${result.files.length} total files; ${result.bytes} bytes. No unexpected files or known credential patterns.`);

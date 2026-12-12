import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readReleaseConfig} from '../scripts/release-config.mjs';
import {mkdtempSync,writeFileSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';

test('preview never silently enables the production verification profile', () => {
  assert.deepEqual(readReleaseConfig(undefined,'preview'), {indexPublicSite:false});
});
test('real verification codes do not bypass the existing legal/indexing gate', () => {
  assert.throws(() => readReleaseConfig(undefined,'production'), /Production indexing is blocked/);
});
test('approved production input inherits the owner verification codes', () => {
  const dir=mkdtempSync(path.join(tmpdir(),'wish-profile-'));
  const previous=process.env.WISH_INDEXING_APPROVED;
  try {
    process.env.WISH_INDEXING_APPROVED='true';
    const file=path.join(dir,'synthetic.json');
    writeFileSync(file, JSON.stringify({operator:'TEST OPERATOR',contactUrl:'https://example.test/contact',offer:{text:'TEST OFFER'},privacy:{text:'TEST PRIVACY'},cookies:{text:'TEST COOKIES'}}));
    const result=readReleaseConfig(file,'production',true);
    assert.equal(result.yandexVerification,'9699fe21118d0d69');
    assert.equal(result.googleVerification,'NZYR005JcwbDjFBCmIhGDRJxqYfI-OZmXlqph95MODE');
    assert.equal(result.metrikaCounterId,'114800673');
    assert.equal(result.offer.text,'TEST OFFER');
  } finally {
    if (previous===undefined) delete process.env.WISH_INDEXING_APPROVED; else process.env.WISH_INDEXING_APPROVED=previous;
    rmSync(dir,{recursive:true});
  }
});

test('first-party collection requires its explicit approval and both policy texts', () => {
  const dir=mkdtempSync(path.join(tmpdir(),'wish-stats-profile-'));
  const previous=process.env.WISH_PUBLIC_STATS_APPROVED;
  const file=path.join(dir,'synthetic.json');
  try {
    const config={publicStats:true,privacy:{text:'TEST PRIVACY'},cookies:{text:'TEST COOKIES'}};
    writeFileSync(file, JSON.stringify(config));
    delete process.env.WISH_PUBLIC_STATS_APPROVED;
    assert.throws(() => readReleaseConfig(file,'preview'), /Approve public statistics/);
    process.env.WISH_PUBLIC_STATS_APPROVED='true';
    const approved=readReleaseConfig(file,'preview');
    assert.equal(approved.publicStats,true);
    assert.equal(approved.metrikaCounterId,undefined);
    writeFileSync(file, JSON.stringify({...config,cookies:{url:'https://example.test/old-policy'}}));
    assert.throws(() => readReleaseConfig(file,'preview'), /Approve public statistics/);
  } finally {
    if (previous===undefined) delete process.env.WISH_PUBLIC_STATS_APPROVED; else process.env.WISH_PUBLIC_STATS_APPROVED=previous;
    rmSync(dir,{recursive:true});
  }
});

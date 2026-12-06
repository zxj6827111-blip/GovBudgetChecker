const test = require('node:test');
const assert = require('node:assert/strict');

const { buildUvicornArgs, resolveRuntimeRole } = require('./backend-prod.cjs');

test('生产入口不带 --reload', () => {
  const args = buildUvicornArgs(18743);
  assert.equal(args.includes('--reload'), false);
  assert.equal(args.includes('api.main:app'), true);
  assert.equal(args.includes('18743'), true);
});

test('生产入口只监听回环地址', () => {
  const args = buildUvicornArgs(18743);
  assert.equal(args[args.indexOf('--host') + 1], '127.0.0.1');
});

test('role=all 与 role=api 可用，worker 明确拒绝', () => {
  assert.equal(resolveRuntimeRole('all'), 'all');
  assert.equal(resolveRuntimeRole('api'), 'api');
  assert.throws(() => resolveRuntimeRole('worker'), /python -m api.worker/);
});

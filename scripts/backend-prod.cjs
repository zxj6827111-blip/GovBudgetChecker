"use strict";

/**
 * 宿主机生产入口（WP-03）：不带 --reload 启动后端。
 *
 * - 默认 JOB_QUEUE_ROLE=all：单进程内嵌队列，适合本机/单机部署；
 * - JOB_QUEUE_ROLE=api：只起 API，另起 `python -m api.worker` 承担分析队列；
 * - JOB_QUEUE_ROLE=worker 请直接运行 Worker 模块，不要用本入口。
 *
 * 用法：npm run backend:prod
 */

const fs = require('node:fs');
const { spawn } = require('node:child_process');
const path = require('node:path');

const projectRoot = path.resolve(__dirname, '..');
const venvPython =
  process.platform === 'win32'
    ? path.join(projectRoot, '.venv', 'Scripts', 'python.exe')
    : path.join(projectRoot, '.venv', 'bin', 'python');
const pythonCommand = fs.existsSync(venvPython)
  ? venvPython
  : process.platform === 'win32'
    ? 'python.exe'
    : 'python3';

function loadRootEnv() {
  try {
    const content = fs.readFileSync(path.join(projectRoot, '.env'), 'utf8');
    const values = {};
    for (const line of content.split(/\r?\n/)) {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith('#')) continue;
      const match = trimmed.match(/^([A-Za-z_][A-Za-z0-9_]*)=(.*)$/);
      if (match) {
        values[match[1]] = match[2].trim().replace(/^['"]|['"]$/g, '');
      }
    }
    return values;
  } catch {
    return {};
  }
}

function resolveRuntimeRole(role) {
  const normalized = String(role || 'all').trim().toLowerCase();
  if (!['all', 'api'].includes(normalized)) {
    throw new Error(
      `backend:prod 不支持 JOB_QUEUE_ROLE=${normalized}；Worker 请运行 python -m api.worker`,
    );
  }
  return normalized;
}

function buildUvicornArgs(port) {
  // 生产入口不监听 0.0.0.0：外部访问继续由 Cloudflare/反向代理承担。
  return [
    '-m',
    'uvicorn',
    'api.main:app',
    '--host',
    '127.0.0.1',
    '--port',
    String(port),
  ];
}

function main() {
  const rootEnv = loadRootEnv();
  const env = {
    ...Object.fromEntries(
      Object.entries(rootEnv).filter(([key]) => process.env[key] === undefined),
    ),
    ...process.env,
  };
  const role = resolveRuntimeRole(env.JOB_QUEUE_ROLE);
  const port = Number(env.GOVBUDGET_BACKEND_PORT || rootEnv.GOVBUDGET_BACKEND_PORT || '18743');
  if (!Number.isInteger(port) || port <= 0 || port > 65535) {
    throw new Error(`无效的 GOVBUDGET_BACKEND_PORT=${env.GOVBUDGET_BACKEND_PORT}`);
  }

  env.JOB_QUEUE_ROLE = role;
  env.GOVBUDGET_API_PROCESSES =
    env.GOVBUDGET_API_PROCESSES || rootEnv.GOVBUDGET_API_PROCESSES || '1';
  if (role === 'api') {
    env.GOVBUDGET_WORKER_PROCESSES =
      env.GOVBUDGET_WORKER_PROCESSES || rootEnv.GOVBUDGET_WORKER_PROCESSES || '1';
    process.stdout.write(
      '[backend:prod] role=api：请同时运行 python -m api.worker 消费分析队列。\n',
    );
  } else {
    env.GOVBUDGET_WORKER_PROCESSES =
      env.GOVBUDGET_WORKER_PROCESSES || rootEnv.GOVBUDGET_WORKER_PROCESSES || '0';
    process.stdout.write('[backend:prod] role=all：使用单进程内嵌队列。\n');
  }

  const logPath = path.resolve(
    projectRoot,
    env.GOVBUDGET_BACKEND_LOG || path.join('logs', `backend_prod_${port}.log`),
  );
  fs.mkdirSync(path.dirname(logPath), { recursive: true });
  const sink = fs.createWriteStream(logPath, { flags: 'a' });
  sink.on('error', () => {});
  sink.write(
    `\n=== ${new Date().toISOString()} backend:prod start port=${port} role=${role} ===\n`,
  );

  const child = spawn(pythonCommand, buildUvicornArgs(port), {
    cwd: projectRoot,
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  const forward = (stream, target) => {
    if (!stream) return;
    stream.setEncoding('utf8');
    stream.on('data', (chunk) => {
      sink.write(chunk);
      target.write(chunk);
    });
  };
  forward(child.stdout, process.stdout);
  forward(child.stderr, process.stderr);

  child.on('exit', (code, signal) => {
    sink.write(
      `=== ${new Date().toISOString()} backend:prod exit code=${code} signal=${signal} ===\n`,
    );
    sink.end();
    process.exit(code ?? (signal ? 1 : 0));
  });

  for (const signal of ['SIGINT', 'SIGTERM']) {
    process.on(signal, () => {
      if (!child.killed) child.kill(signal);
    });
  }

  process.stdout.write(`[backend:prod] 日志：${path.relative(projectRoot, logPath)}\n`);
}

if (require.main === module) {
  try {
    main();
  } catch (error) {
    process.stderr.write(`[backend:prod] ${error.message}\n`);
    process.exit(1);
  }
}

module.exports = { buildUvicornArgs, loadRootEnv, resolveRuntimeRole };

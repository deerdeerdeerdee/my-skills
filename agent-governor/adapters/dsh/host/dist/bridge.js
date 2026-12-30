import { spawn, spawnSync } from 'node:child_process';

function resolveAgovCommand(event, repoRoot, options = {}) {
  const configured = options.agovBin ?? process.env.AGOV_BIN ?? 'agov';
  const hookArgs = ['hook', 'dsh', event];
  if (repoRoot) {
    hookArgs.push('--repo', repoRoot);
  }
  if (options.stateDir) {
    hookArgs.push('--state-dir', options.stateDir);
  }
  if (Array.isArray(configured) && configured.length > 0) {
    return { command: String(configured[0]), args: [...configured.slice(1).map(String), ...hookArgs] };
  }
  const bin = String(configured || 'agov');
  if (process.platform === 'win32' && /\.(cmd|bat)$/i.test(bin)) {
    return { command: 'cmd.exe', args: ['/c', bin, ...hookArgs] };
  }
  return { command: bin, args: hookArgs };
}

function parseJsonSafe(raw) {
  const text = String(raw || '').trim();
  if (!text) return {};
  try {
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

export function invokeAgovHookAsync(event, payload, options = {}) {
  if (typeof options.invoker === 'function') {
    return Promise.resolve(options.invoker(event, payload, options));
  }
  const timeoutMs = Number.isFinite(options.timeoutMs) ? Math.max(200, options.timeoutMs) : 4000;
  const repoRoot = options.repoRoot || payload?.cwd || '';
  const { command, args } = resolveAgovCommand(event, repoRoot, options);

  return new Promise((resolve) => {
    let settled = false;
    let stdout = '';
    let child;
    try {
      child = spawn(command, args, {
        cwd: repoRoot || undefined,
        windowsHide: true,
        stdio: ['pipe', 'pipe', 'pipe'],
        env: options.env || process.env,
      });
    } catch {
      resolve({});
      return;
    }

    const done = (val) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(val);
    };

    const timer = setTimeout(() => {
      try {
        child.kill('SIGKILL');
      } catch {
        // ignore kill error
      }
      done({});
    }, timeoutMs);

    child.stdout?.setEncoding('utf8');
    child.stdout?.on('data', (chunk) => {
      stdout += chunk;
    });
    child.on('error', () => done({}));
    child.on('close', (code) => {
      if (code !== 0) {
        done({});
        return;
      }
      done(parseJsonSafe(stdout));
    });

    try {
      child.stdin?.end(JSON.stringify(payload ?? {}));
    } catch {
      // ignore broken pipe
    }
  });
}

export function invokeAgovHookSync(event, payload, options = {}) {
  if (typeof options.syncInvoker === 'function') {
    return options.syncInvoker(event, payload, options) || {};
  }
  const timeoutMs = Number.isFinite(options.timeoutMs) ? Math.max(200, options.timeoutMs) : 1500;
  const repoRoot = options.repoRoot || payload?.cwd || '';
  const { command, args } = resolveAgovCommand(event, repoRoot, options);
  try {
    const res = spawnSync(command, args, {
      cwd: repoRoot || undefined,
      input: JSON.stringify(payload ?? {}),
      encoding: 'utf8',
      timeout: timeoutMs,
      windowsHide: true,
      env: options.env || process.env,
    });
    if (res.error || res.status !== 0) return {};
    return parseJsonSafe(res.stdout);
  } catch {
    return {};
  }
}

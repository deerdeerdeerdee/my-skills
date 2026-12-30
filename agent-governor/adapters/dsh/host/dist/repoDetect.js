import fs from 'node:fs';
import path from 'node:path';

const DEFAULT_TTL_MS = 15000;
const MAX_CACHE_ENTRIES = 256;
const _repoCache = new Map();

/**
 * Walk upward from `cwd` stopping at the nearest `.git` boundary.
 * Returns the governed repo root if `.agent-governor/governor.yaml` exists,
 * or `null` immediately for ungoverned repositories / directories.
 */
export function findGovernedRepoRoot(cwd, options = {}) {
  if (!cwd || typeof cwd !== 'string') return null;
  const ttlMs = Number.isFinite(options.ttlMs) ? Math.max(0, options.ttlMs) : DEFAULT_TTL_MS;
  const resolved = path.resolve(cwd);
  const now = Date.now();

  if (ttlMs > 0) {
    const cached = _repoCache.get(resolved);
    if (cached !== undefined && cached.expiresAt > now) {
      return cached.repoRoot;
    }
  }

  let cur = resolved;
  let found = null;
  while (true) {
    const manifest = path.join(cur, '.agent-governor', 'governor.yaml');
    if (fs.existsSync(manifest)) {
      found = cur;
      break;
    }
    if (fs.existsSync(path.join(cur, '.git'))) {
      // Nearest git boundary has no governor manifest -> ungoverned repo
      found = null;
      break;
    }
    const parent = path.dirname(cur);
    if (parent === cur) {
      break;
    }
    cur = parent;
  }

  if (ttlMs > 0) {
    if (_repoCache.size >= MAX_CACHE_ENTRIES) {
      _repoCache.clear();
    }
    _repoCache.set(resolved, { repoRoot: found, expiresAt: now + ttlMs });
  }
  return found;
}

export function clearRepoCache() {
  _repoCache.clear();
}

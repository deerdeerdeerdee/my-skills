import { randomUUID } from 'node:crypto';
import { invokeAgovHookAsync, invokeAgovHookSync } from './bridge.js';
import { clearRepoCache, findGovernedRepoRoot } from './repoDetect.js';

export { clearRepoCache, findGovernedRepoRoot };

export const name = 'dsh-agov-guard';
export const inject = ['tools', 'systemPrompt'];
export const BRIEF_SECTION_NAME = 'agov:session-brief';
export const BRIEF_SECTION_ORDER = 195;

function createLog(ctx) {
  return (level, message) => {
    try {
      if (ctx?.logger && typeof ctx.logger[level] === 'function') {
        ctx.logger[level](message);
      } else if (typeof ctx?.log === 'function') {
        ctx.log(level, message);
      }
    } catch {
      // keep host resilient
    }
  };
}

function resolveSessionCwd(ctx, agent, config = {}) {
  try {
    const wd = typeof ctx?.get === 'function' ? ctx.get('workingDirectory') : ctx?.workingDirectory;
    if (wd && typeof wd.get === 'function' && agent?.session) {
      const resolved = wd.get(agent.session);
      if (typeof resolved === 'string' && resolved.trim()) return resolved;
    }
  } catch {
    // fallback below
  }
  if (typeof agent?.cwd === 'string' && agent.cwd.trim()) return agent.cwd;
  if (typeof agent?.workingDirectory === 'string' && agent.workingDirectory.trim()) return agent.workingDirectory;
  if (typeof config?.defaultCwd === 'string' && config.defaultCwd.trim()) return config.defaultCwd;
  return process.cwd();
}

function extractMessageText(message) {
  if (!message) return '';
  if (typeof message.content === 'string') return message.content.trim();
  if (Array.isArray(message.content)) {
    return message.content
      .map((blk) => (blk && typeof blk.text === 'string' ? blk.text : ''))
      .filter(Boolean)
      .join('\n')
      .trim();
  }
  return '';
}

function findLatestUserMessage(messages) {
  if (!Array.isArray(messages)) return null;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const msg = messages[i];
    if (!msg || typeof msg !== 'object') continue;
    const srcKind = msg.source?.kind;
    if (srcKind === 'user') return msg;
    if (!srcKind && msg.role === 'user') return msg;
  }
  return null;
}

function buildReminderMessage(text) {
  return Object.freeze({
    id: randomUUID(),
    role: 'user',
    content: Object.freeze([
      Object.freeze({
        type: 'text',
        text: `<system-reminder>\n${text}\n</system-reminder>`,
      }),
    ]),
    source: Object.freeze({
      kind: name,
      form: 'snapshot',
      sections: Object.freeze([Object.freeze({ name, text })]),
    }),
  });
}

export function createAgovPluginHandlers(ctx, pluginConfig = {}) {
  const config = pluginConfig && typeof pluginConfig === 'object' ? pluginConfig : {};
  const enabled = config.enabled !== false;
  const log = createLog(ctx);
  const briefCache = new Map();
  const briefTtlMs = Number.isFinite(config.briefTtlMs) ? Math.max(0, config.briefTtlMs) : 60000;
  const seenPromptIds = new WeakMap();
  const pendingPreContexts = new WeakMap();

  const bridgeOpts = (repoRoot) => ({
    repoRoot,
    agovBin: config.agovBin,
    stateDir: config.stateDir,
    timeoutMs: config.timeoutMs,
    invoker: config.invoker,
    syncInvoker: config.syncInvoker,
    env: config.env,
  });

  const detectRepo = (agent) => {
    const cwd = resolveSessionCwd(ctx, agent, config);
    const repoRoot = findGovernedRepoRoot(cwd, { ttlMs: config.repoCacheTtlMs });
    return { cwd, repoRoot };
  };

  async function warmSessionBrief(agent) {
    if (!enabled) return '';
    const { cwd, repoRoot } = detectRepo(agent);
    if (!repoRoot) return '';
    const res = await invokeAgovHookAsync(
      'SessionStart',
      { session_id: agent?.id || 'default', cwd },
      bridgeOpts(repoRoot),
    );
    const text = typeof res?.additionalContext === 'string' ? res.additionalContext.trim() : '';
    if (text) {
      briefCache.set(repoRoot, { text, expiresAt: Date.now() + briefTtlMs });
    }
    return text;
  }

  function getSessionBriefSync(context) {
    if (!enabled) return '';
    const agent = context?.agent ?? context?.scope;
    const { cwd, repoRoot } = detectRepo(agent);
    if (!repoRoot) return '';
    const now = Date.now();
    const cached = briefCache.get(repoRoot);
    if (cached && cached.expiresAt > now) {
      return cached.text;
    }
    if (config.allowSyncBriefFallback === false) return '';
    const res = invokeAgovHookSync(
      'SessionStart',
      { session_id: agent?.id || 'default', cwd },
      bridgeOpts(repoRoot),
    );
    const text = typeof res?.additionalContext === 'string' ? res.additionalContext.trim() : '';
    if (text) {
      briefCache.set(repoRoot, { text, expiresAt: now + briefTtlMs });
    }
    return text;
  }

  async function onPreStep(payload, next) {
    const decision = await next();
    if (!enabled || !decision || decision.kind === 'reject' || payload?.signal?.aborted) {
      return decision;
    }
    const agent = payload?.agent;
    const { cwd, repoRoot } = detectRepo(agent);
    if (!repoRoot) return decision;

    const messages = Array.isArray(decision.messages)
      ? decision.messages
      : (Array.isArray(payload?.messages) ? payload.messages : []);
    const userMsg = findLatestUserMessage(messages);
    if (!userMsg) return decision;

    const promptText = extractMessageText(userMsg);
    if (!promptText) return decision;

    const msgKey = userMsg.id || `${payload?.turn ?? 0}:${promptText.slice(0, 64)}`;
    if (agent) {
      if (seenPromptIds.get(agent) === msgKey) return decision;
      seenPromptIds.set(agent, msgKey);
    }

    const res = await invokeAgovHookAsync(
      'PreStep',
      {
        session_id: agent?.id || 'default',
        cwd,
        prompt: promptText,
        turn: payload?.turn ?? 0,
      },
      bridgeOpts(repoRoot),
    );
    const injectText = typeof res?.additionalContext === 'string' ? res.additionalContext.trim() : '';
    if (!injectText) return decision;

    const reminder = buildReminderMessage(injectText);
    return {
      ...decision,
      messages: [...messages, reminder],
    };
  }

  async function onPreExecute(exec, next) {
    if (!enabled) return next();
    const { cwd, repoRoot } = detectRepo(exec?.agent);
    if (!repoRoot) return next();

    const res = await invokeAgovHookAsync(
      'PreToolUse',
      {
        session_id: exec?.agent?.id || 'default',
        cwd,
        tool_name: exec?.name || '',
        tool_input: exec?.arguments ?? {},
      },
      bridgeOpts(repoRoot),
    );

    if (res?.kind === 'deny' || res?.kind === 'ask') {
      const reason = String(res.reason || 'Blocked by capability governance guard.');
      log('warn', `${name}: ${res.kind} tool "${exec?.name || ''}" in ${repoRoot}`);
      return { kind: res.kind, reason };
    }
    if (typeof res?.additionalContext === 'string' && res.additionalContext.trim() && exec && typeof exec === 'object') {
      pendingPreContexts.set(exec, res.additionalContext.trim());
    }
    return next();
  }

  async function onPostExecute(exec, result, next) {
    const downstream = await next();
    if (!enabled) return downstream;
    const { cwd, repoRoot } = detectRepo(exec?.agent);
    if (!repoRoot) return downstream;

    const preCtx = exec && typeof exec === 'object' ? pendingPreContexts.get(exec) : '';
    if (exec && typeof exec === 'object') pendingPreContexts.delete(exec);

    const isErr = Boolean(result?.isError);
    const res = await invokeAgovHookAsync(
      'PostToolUse',
      {
        session_id: exec?.agent?.id || 'default',
        cwd,
        tool_name: exec?.name || '',
        tool_input: exec?.arguments ?? {},
        isError: isErr,
        error: isErr ? String(result?.error?.message || 'tool_error') : null,
      },
      bridgeOpts(repoRoot),
    );

    const extraTexts = [];
    if (preCtx) extraTexts.push(preCtx);
    if (typeof res?.additionalContext === 'string' && res.additionalContext.trim()) {
      extraTexts.push(res.additionalContext.trim());
    }
    if (extraTexts.length === 0) return downstream;

    const extraMsgs = extraTexts.map((t) => buildReminderMessage(t));
    const prev = Array.isArray(downstream?.additionalContexts) ? downstream.additionalContexts : [];
    return {
      ...(downstream && typeof downstream === 'object' ? downstream : { kind: 'accept' }),
      additionalContexts: [...extraMsgs, ...prev],
    };
  }

  function onDisposed(payload) {
    if (payload?.agent) {
      seenPromptIds.delete(payload.agent);
    }
  }

  return {
    warmSessionBrief,
    getSessionBriefSync,
    onPreStep,
    onPreExecute,
    onPostExecute,
    onDisposed,
  };
}

export async function apply(ctx, pluginConfig = {}) {
  const log = createLog(ctx);
  if (pluginConfig?.enabled === false) {
    log('info', `${name}: disabled by config`);
    return;
  }

  const handlers = createAgovPluginHandlers(ctx, pluginConfig);
  const onSessionStart = (payload) => {
    void handlers.warmSessionBrief(payload?.agent);
  };

  ctx.on('agent/session-start', onSessionStart);
  ctx.on('agent/created', onSessionStart);
  ctx.on('agent/pre-step', handlers.onPreStep, { prepend: true });
  ctx.on('tools/pre-execute', handlers.onPreExecute);
  ctx.on('tools/post-execute', handlers.onPostExecute);
  ctx.on('agent/disposed', handlers.onDisposed);

  if (ctx?.systemPrompt && typeof ctx.systemPrompt.section === 'function') {
    const reg = () =>
      ctx.systemPrompt.section({
        name: BRIEF_SECTION_NAME,
        order: BRIEF_SECTION_ORDER,
        text: (context) => handlers.getSessionBriefSync(context),
      });
    if (typeof ctx.effect === 'function') {
      ctx.effect(reg);
    } else {
      reg();
    }
  }

  log('info', `${name}: active (memory short-circuit enabled outside governed repos)`);
}

export const setup = apply;

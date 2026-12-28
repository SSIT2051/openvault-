// Keeps the sandbox awake and serving from outside the sandbox.
//
// A paused sandbox cannot resume itself, and a conversation only stays alive
// while somebody is using it, so a laptop being closed stops the pipeline. This
// runs on a cron trigger instead. Each run:
//   1. asks the cloud API for the conversation, which reports the sandbox state
//      and the hostname it currently answers on (a resumed sandbox comes back on
//      a new name, so this is the only trustworthy source for the address),
//   2. points the KV origin at that name, which is what the catalogue proxy and
//      this keeper read,
//   3. pokes the app, and runs one trivial command so the run keeps counting as
//      active,
//   4. resumes a paused sandbox, and starts the control plane inside a live one.

// Fire and forget: the start itself is detached, so the agent server answers at
  // once. Waiting for it hits the edge's 100s limit (HTTP 524) while the start is
  // in fact still running, which reads like a failure when nothing is wrong.
const START_CMD =
  "cd /workspace/project && OV_HOME=/workspace/project/.runtime/ov " +
  "nohup setsid ./deploy/autostart.sh >.runtime/ov/keeper-start.log 2>&1 </dev/null & " +
  "echo launched";
const LOCK_KEY = "keeper:lock";
const TOUCH_KEY = "keeper:touched";

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function call(url, key, init = {}, ms = 20000) {
  const response = await fetch(url, {
    ...init,
    headers: {
      Authorization: `Bearer ${key}`,
      "content-type": "application/json",
      ...(init.headers || {}),
    },
    signal: AbortSignal.timeout(ms),
  });
  const text = await response.text();
  if (!response.ok) {
    throw new Error(`${init.method || "GET"} ${url} -> HTTP ${response.status}: ${text.slice(0, 160)}`);
  }
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

async function record(cloud, key, conversation) {
  const body = await call(`${cloud}/api/v1/app-conversations?ids=${conversation}`, key);
  const item = Array.isArray(body) ? body[0] : body;
  if (!item || !item.id) throw new Error("cloud API returned no conversation");
  return item;
}

// conversation_url is https://<sandbox>.prod-runtime.all-hands.dev/api/conversations/<id>;
// the public side of the same sandbox is the work-1 name in front of that host.
function originFrom(conversationUrl) {
  try {
    const host = new URL(conversationUrl).hostname;
    if (!host.endsWith(".prod-runtime.all-hands.dev")) return "";
    return `https://${host.startsWith("work-") ? host : `work-1-${host}`}`;
  } catch {
    return "";
  }
}

async function healthy(origin) {
  if (!origin) return false;
  try {
    const response = await fetch(`${origin}/api/health?keeper=${Date.now()}`, {
      cf: { cacheTtl: 0, cacheEverything: false },
      headers: { "x-onionvault-live": "1", "user-agent": "onionvault-keeper/1" },
      signal: AbortSignal.timeout(12000),
    });
    return response.ok;
  } catch {
    return false;
  }
}

async function shell(record_, command, ms) {
  const agent = String(record_.conversation_url || "").split("/api/conversations")[0];
  const session = record_.session_api_key;
  if (!agent || !session) throw new Error("no agent address or session key");
  return call(
    `${agent}/api/bash/execute_bash_command`,
    "",
    {
      method: "POST",
      headers: { "X-Session-API-Key": session },
      body: JSON.stringify({ command, timeout: Math.round(ms / 1000) }),
    },
    ms,
  );
}

export async function keeper(env) {
  const key = env.OPENHANDS_API_KEY;
  if (!key) return { ok: false, reason: "OPENHANDS_API_KEY is not configured" };
  const cloud = (env.OV_CLOUD || "https://app.all-hands.dev").replace(/\/+$/, "");
  const kv = env.ONIONVAULT_ORIGIN;
  if (await kv?.get?.(LOCK_KEY)) return { ok: true, skipped: "another run is in flight" };
  await kv?.put?.(LOCK_KEY, String(Date.now()), { expirationTtl: 300 });

  const state = { at: new Date().toISOString() };
  try {
    const live = await record(cloud, key, env.OV_CONVERSATION_ID);
    state.sandbox = live.sandbox_status;
    state.execution = live.execution_status;
    const origin = originFrom(live.conversation_url) || (await kv?.get?.("origin")) || "";
    state.origin = origin;
    if (origin && origin !== (await kv?.get?.("origin"))) await kv?.put?.("origin", origin);

    if (await healthy(origin)) {
      state.health = "up";
      const touched = Number(await kv?.get?.(TOUCH_KEY)) || 0;
      if (Date.now() - touched > 240000) {
        try {
          await shell(live, "true", 20000);
          await kv?.put?.(TOUCH_KEY, String(Date.now()));
          state.touched = true;
        } catch (error) {
          state.touchError = String(error.message).slice(0, 120);
        }
      }
      state.ok = true;
      return state;
    }

    state.health = "down";
    if (live.sandbox_status !== "RUNNING") {
      await call(`${cloud}/api/v1/sandboxes/${live.sandbox_id}/resume`, key, { method: "POST" }, 60000);
      state.resumed = true;
      for (let i = 0; i < 10; i++) {
        await sleep(5000);
        if (await healthy(origin)) {
          state.ok = true;
          state.health = "up";
          return state;
        }
      }
    }

    // The sandbox is live, so what is missing is the application inside it.
    try {
      await shell(live, START_CMD, 45000);
      state.started = true;
    } catch (error) {
      state.startError = String(error.message).slice(0, 120);
    }
    for (let i = 0; i < 18; i++) {
      await sleep(5000);
      if (await healthy(origin)) {
        state.ok = true;
        state.health = "up";
        break;
      }
    }
    return state;
  } catch (error) {
    state.ok = false;
    state.error = String(error.message || error).slice(0, 240);
    return state;
  } finally {
    await kv?.put?.("keeper:last", JSON.stringify(state)).catch?.(() => {});
    await kv?.delete?.(LOCK_KEY);
  }
}

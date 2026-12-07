// Loads each GET in a tab of an already running Brave (or any Chromium) over the
// DevTools protocol and hands back the rendered HTML, so the engine's own parser
// reads what a person's browser would have shown.
const DEFAULT_ENDPOINT = "http://127.0.0.1:9333";
const SETTLE_MS = 20_000;
const POLL_MS = 400;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

class Cdp {
  constructor(endpoint) {
    this.endpoint = endpoint;
    this.ws = null;
    this.seq = 0;
    this.pending = new Map();
    this.listeners = new Set();
  }

  async connect() {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) return;
    const version = await (await fetch(`${this.endpoint}/json/version`)).json();
    const ws = new WebSocket(version.webSocketDebuggerUrl);
    ws.onmessage = (event) => {
      const msg = JSON.parse(String(event.data));
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        msg.error ? reject(new Error(msg.error.message)) : resolve(msg.result);
      } else if (msg.method) {
        for (const listener of this.listeners) listener(msg);
      }
    };
    ws.onclose = () => {
      for (const { reject } of this.pending.values()) reject(new Error("browser connection closed"));
      this.pending.clear();
      this.ws = null;
    };
    await new Promise((resolve, reject) => {
      ws.onopen = resolve;
      ws.onerror = () => reject(new Error(`cannot reach the browser at ${this.endpoint}`));
    });
    this.ws = ws;
  }

  send(method, params = {}, sessionId) {
    const id = ++this.seq;
    this.ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
    return new Promise((resolve, reject) => this.pending.set(id, { resolve, reject }));
  }
}

export default class BraveCdpTransport {
  name = "brave-cdp";
  displayName = "Browser (DevTools)";
  description = "Loads pages in a running Chromium browser through its DevTools port.";
  handlesChallenges = true;
  timeoutMs = 30_000;
  settingsSchema = [
    { key: "endpoint", label: "DevTools endpoint", type: "text", default: DEFAULT_ENDPOINT },
  ];

  constructor() {
    this.cdp = new Cdp(process.env.DEGOOG_BROWSER_ENDPOINT || DEFAULT_ENDPOINT);
  }

  configure(settings) {
    if (typeof settings.endpoint === "string" && settings.endpoint.trim()) {
      this.cdp = new Cdp(settings.endpoint.trim());
    }
  }

  available() {
    return true;
  }

  async fetch(url, options, context) {
    if ((options.method ?? "GET").toUpperCase() !== "GET" || options.body) {
      return context.fetch(url, options);
    }
    await this.cdp.connect();
    const cdp = this.cdp;
    const { targetId } = await cdp.send("Target.createTarget", { url: "about:blank", background: true });
    try {
      const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: true });
      let status = 0;
      let headers = {};
      const onEvent = (msg) => {
        if (msg.sessionId !== sessionId || msg.method !== "Network.responseReceived") return;
        if (msg.params.type !== "Document") return;
        status = msg.params.response.status;
        headers = msg.params.response.headers;
      };
      cdp.listeners.add(onEvent);
      try {
        await cdp.send("Network.enable", {}, sessionId);
        if (options.headers?.["Accept-Language"]) {
          await cdp.send("Network.setExtraHTTPHeaders", { headers: { "Accept-Language": options.headers["Accept-Language"] } }, sessionId);
        }
        await cdp.send("Page.navigate", { url }, sessionId);
        const html = await this.#settle(sessionId, options);
        const contentType = Object.entries(headers).find(([k]) => k.toLowerCase() === "content-type")?.[1];
        return new Response(html, {
          status: status || 200,
          headers: { "content-type": contentType || "text/html; charset=utf-8" },
        });
      } finally {
        cdp.listeners.delete(onEvent);
      }
    } finally {
      cdp.send("Target.closeTarget", { targetId }).catch(() => {});
    }
  }

  // Wait for the document to finish and for any in-page check (Anubis and the like) to move on.
  async #settle(sessionId, options) {
    const want = options.match?.domMatch;
    const deadline = Date.now() + SETTLE_MS;
    let html = "";
    while (Date.now() < deadline) {
      if (options.signal?.aborted) throw options.signal.reason ?? new Error("aborted");
      await sleep(POLL_MS);
      const { result } = await this.cdp.send(
        "Runtime.evaluate",
        {
          expression: `JSON.stringify({ ready: document.readyState, gate: !!document.getElementById("anubis_challenge"),
            match: ${want ? `!!document.querySelector(${JSON.stringify(want)})` : "true"},
            html: document.documentElement.outerHTML })`,
          returnByValue: true,
        },
        sessionId,
      ).catch(() => ({ result: {} }));
      if (!result?.value) continue;
      const page = JSON.parse(result.value);
      html = page.html;
      if (page.ready === "complete" && !page.gate && page.match) return html;
    }
    return html;
  }
}

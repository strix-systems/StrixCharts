/**
 * Local live mode: streams new trades from the server's local-file WebSocket and feeds them
 * into the engine of an already-loaded replay/history session.
 *
 * Design:
 *   - Prereq: a Replay instance has already loaded today's history. Its engine is reused.
 *   - This class opens /api/local/live/ws for the chosen symbol with `since=<engine.now*1000>`.
 *   - Server message shapes:
 *       {type:"hello",  symbol, day, tick, point_value}
 *       {type:"trades", trades:[{t:ms, p:price, q:size, s:sell_bool}, ...]}
 *       {type:"roll",   day}
 *       {type:"error",  message}
 *   - Each batch is converted to the engine's Trade[] shape, run through slicesFromTrades,
 *     and ingested on the next animation frame. Hooks.onAdvance() drives the chart redraw.
 */
import { slicesFromTrades, type Engine, type Trade } from "./engine";

export interface LocalLiveHooks {
  onAdvance(): void;
  onError(msg: string): void;
  onClosed(): void;
}

export class LocalLive {
  private ws: WebSocket | null = null;
  private engine: Engine;
  private symbol: string;
  private dp: number;
  private hooks: LocalLiveHooks;
  private queue: Trade[] = [];
  private raf = 0;
  private lastMs = 0;
  closed = false;

  constructor(engine: Engine, symbol: string, dp: number, hooks: LocalLiveHooks) {
    this.engine = engine;
    this.symbol = symbol;
    this.dp = dp;
    this.hooks = hooks;
  }

  async open(sinceMs: number): Promise<void> {
    this.lastMs = sinceMs;
    const u = new URL("/api/local/live/ws", location.href);
    u.protocol = u.protocol === "https:" ? "wss:" : "ws:";
    u.searchParams.set("symbol", this.symbol);
    u.searchParams.set("since", String(Math.max(0, Math.floor(sinceMs))));
    const ws = this.ws = new WebSocket(u.href);
    await new Promise<void>((resolve, reject) => {
      const t = setTimeout(() => reject(new Error("open timeout")), 10_000);
      ws.onopen = () => { clearTimeout(t); resolve(); };
      ws.onerror = () => { clearTimeout(t); reject(new Error("connection error")); };
    });
    ws.onmessage = (ev) => this.handle(ev.data);
    ws.onerror = () => this.hooks.onError("live socket error");
    ws.onclose = () => {
      if (!this.closed) { this.closed = true; this.hooks.onClosed(); }
    };
    this.raf = requestAnimationFrame(this.frame);
  }

  private handle(raw: unknown): void {
    if (typeof raw !== "string") return;
    let msg: { type: string; trades?: Array<{ t: number; p: number; q: number; s: boolean }>; message?: string };
    try { msg = JSON.parse(raw); } catch { return; }
    if (msg.type === "hello" || msg.type === "roll") return;
    if (msg.type === "error") { this.hooks.onError(msg.message ?? "live error"); return; }
    if (msg.type === "trades" && Array.isArray(msg.trades)) {
      const pScale = Math.pow(10, this.dp);
      for (const t of msg.trades) {
        if (t.t <= this.lastMs) continue;
        this.lastMs = t.t;
        // engine stores prices as scaled integers (p * 10^dp); size as-is
        this.queue.push({ ms: t.t, p: t.p * pScale, q: t.q, sell: !!t.s });
      }
    }
  }

  private frame = (): void => {
    if (this.closed) return;
    if (this.queue.length > 0) {
      try {
        const batch = this.queue;
        this.queue = [];
        const f = slicesFromTrades(batch, 0, Math.pow(10, this.dp));
        this.engine.ingest(f, 0, f.ts.length, 0, 0, f.bigMs.length, this.lastMs / 1000);
        this.hooks.onAdvance();
      } catch (err) {
        console.error("LocalLive ingest error:", err);
      }
    }
    this.raf = requestAnimationFrame(this.frame);
  };

  close(): void {
    if (this.closed) return;
    this.closed = true;
    cancelAnimationFrame(this.raf);
    if (this.ws) {
      try { this.ws.close(1000, "client closed"); } catch (_) {}
      this.ws = null;
    }
  }
}

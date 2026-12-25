// Heartbeat horario: una línea de estado en la consola (y en logs/ con `npm run dev`) para saber, sin abrir nada más,
// si el bot sigue vivo, si llegan las velas de 1 m de las 6 monedas, qué hora evaluó Python por última vez y por qué
// no compró. Si detecta un problema (WebSocket caído, monedas sin velas, Python sin responder, evaluación atrasada o
// paquete de modelos de otro mes) avisa por Telegram una vez por incidente, y otra vez cuando se recupera.
import { escapeHtml } from './api/telegram-client';

export const MS_1H = 3_600_000;
const MS_1M = 60_000;

export interface WsHealth {
    socketOpen: boolean;
    idleMs: number | null;
    reconnects: number;
    closedKlines: Record<string, number>;
    lastClosedOpenTime: Record<string, number>;
    positions: string[];
}

export interface HeartbeatReport {
    line: string;
    problems: string[];
}

const utc = (ms: number) => new Date(ms).toISOString().slice(0, 16).replace('T', ' ');
const pct = (x: unknown) => (typeof x === 'number' && Number.isFinite(x) ? `${(100 * x).toFixed(2)} %` : '?');

/** Arma la línea del heartbeat y la lista de problemas (función pura, probada en test/heartbeat.test.ts). */
export function buildHeartbeat(health: WsHealth, status: any, roster: string[], now: number, periodMs: number): HeartbeatReport {
    const problems: string[] = [];
    const parts: string[] = [];

    // 1. WebSocket
    const idleS = health.idleMs === null ? null : Math.round(health.idleMs / 1000);
    parts.push(`WS ${health.socketOpen ? 'conectado' : 'DESCONECTADO'}` +
        (idleS !== null ? ` (último dato hace ${idleS} s)` : '') +
        (health.reconnects ? `, ${health.reconnects} reconexiones` : ''));
    if (!health.socketOpen) problems.push('WebSocket de Binance desconectado');
    else if (health.idleMs !== null && health.idleMs > 2 * MS_1M) problems.push(`WebSocket sin datos hace ${idleS} s`);

    // 2. Velas cerradas de 1 m recibidas en el periodo
    const counts = roster.map(s => `${s.replace('USDT', '')} ${health.closedKlines[s] ?? 0}`).join(', ');
    parts.push(`velas 1m en ${Math.round(periodMs / MS_1M)} min: ${counts}`);
    if (periodMs >= 10 * MS_1M) {
        const missing = roster.filter(s => !((health.closedKlines[s] ?? 0) > 0));
        if (missing.length) problems.push(`sin velas de 1 m: ${missing.join(', ')}`);
    }

    // 3. Motor Python (multitf_status)
    if (!status || status.error || status.timeout) {
        parts.push(`Python: ${status?.timeout ? 'NO RESPONDE' : `error (${status?.error ?? 'sin respuesta'})`}`);
        problems.push(status?.timeout ? 'el cerebro Python no responde' : `error del cerebro Python: ${status?.error ?? '?'}`);
    } else if (status.enabled === false) {
        parts.push('Python: MULTITF_LIVE apagado');
    } else {
        const lastEval = Number(status.last_evaluated_hour_ms);
        if (Number.isFinite(lastEval)) {
            const lagMin = Math.round((now - (lastEval + MS_1H)) / MS_1M);
            parts.push(`última hora evaluada ${utc(lastEval)} UTC (cerró hace ${lagMin} min)`);
            if (lagMin > 70) {
                const behind = roster.filter(s => {
                    const h = status.last_hour_by_coin_ms?.[s.replace('USDT', '')];
                    return !(Number(h) >= lastEval + MS_1H);
                });
                problems.push(`Python lleva ${lagMin} min sin evaluar una hora nueva` +
                    (behind.length && behind.length < roster.length ? ` (atrasadas: ${behind.join(', ')})` : ''));
            }
        } else {
            parts.push('sin hora evaluada todavía');
        }
        const d = status.last_decision;
        if (d) {
            const best = d.best_coin ? `${d.best_coin} p72 ${pct(d.best_p72)} vs umbral ${pct(d.threshold)}` : 'sin predicción';
            const blocks = [d.news_blocked ? 'bloqueo macro' : '', d.monthly_blocked ? 'freno mensual' : ''].filter(Boolean);
            const reason = !d.actions?.length && d.no_trade_reason ? ` (${d.no_trade_reason})` : '';
            parts.push(`régimen ${d.regime ?? '?'} (BTC vs SMA200 ${pct(d.btc_reg)}, BTC 24h ${pct(d.btc_r24h)}), mejor: ${best}` +
                (blocks.length ? `, ${blocks.join(' + ')}` : '') +
                `, acciones: ${d.actions?.length ? d.actions.join(', ') : `ninguna${reason}`}`);
        }
        const nPos = Object.keys(status.positions ?? {}).length;
        parts.push(`posiciones motor ${nPos} / Node ${health.positions.length}` +
            (health.positions.length ? ` (${health.positions.join(', ')})` : ''));
        if (Number.isFinite(Number(status.equity_est))) {
            parts.push(`capital ~${Number(status.equity_est).toFixed(2)} USDT`);
        }
        if (Number(status.gaps_recovered_1m) > 0) {
            parts.push(`huecos 1m recuperados: ${Number(status.gaps_recovered_1m)}`);
        }
        const month = new Date(now).toISOString().slice(0, 7);
        parts.push(`modelo ${status.bundle_month ?? '?'}`);
        if (status.bundle_month && status.bundle_month !== month) {
            problems.push(`el paquete de modelos es de ${status.bundle_month} y el mes actual es ${month}: ejecuta npm run multitf:retrain y reinicia`);
        }
    }

    return { line: `[HEARTBEAT] ${utc(now)} UTC | ${parts.join(' | ')}`, problems };
}

export interface HeartbeatDeps {
    getHealth: () => WsHealth;
    askStatus: () => Promise<any>;
    notify: (message: string) => unknown;
    roster: string[];
    log?: (line: string) => void;
    warn?: (line: string) => void;
    now?: () => number;
    statusTimeoutMs?: number;
    dailyHourUtc?: number;          // hora UTC del resumen diario por Telegram (12 UTC = 08:00 en Venezuela)
}

/** Programa el heartbeat: uno al minuto de arrancar y luego a los HH:02 UTC (tras la evaluación de la hora). */
export class Heartbeat {
    private timer: ReturnType<typeof setTimeout> | null = null;
    private lastAt: number;
    private activeProblems = '';
    private lastDailyKey = '';
    private readonly now: () => number;

    constructor(private deps: HeartbeatDeps) {
        this.now = deps.now ?? Date.now;
        this.lastAt = this.now();
    }

    start(firstDelayMs = MS_1M) {
        this.schedule(firstDelayMs);
    }

    stop() {
        if (this.timer) clearTimeout(this.timer);
        this.timer = null;
    }

    private schedule(delayMs: number) {
        this.timer = setTimeout(() => {
            this.beat().catch(err => console.error('[HEARTBEAT] Error:', err?.message ?? err)).finally(() => {
                const now = this.now();
                const next = Math.floor(now / MS_1H) * MS_1H + MS_1H + 2 * MS_1M;
                this.schedule(Math.max(MS_1M, next - now));
            });
        }, delayMs);
        (this.timer as any).unref?.();
    }

    async beat(): Promise<HeartbeatReport> {
        const now = this.now();
        const periodMs = now - this.lastAt;
        this.lastAt = now;
        const health = this.deps.getHealth();
        let status: any;
        try {
            const timeout = new Promise(resolve => setTimeout(() => resolve({ timeout: true }), this.deps.statusTimeoutMs ?? 15_000).unref?.());
            status = await Promise.race([this.deps.askStatus(), timeout]);
        } catch (error: any) {
            status = { error: error?.message ?? String(error) };
        }
        const report = buildHeartbeat(health, status, this.deps.roster, now, periodMs);
        (this.deps.log ?? console.log)(report.line);

        const key = report.problems.join(' ; ');
        if (key && key !== this.activeProblems) {
            (this.deps.warn ?? console.warn)(`[HEARTBEAT] PROBLEMA: ${key}`);
            this.notify(`🚨 <b>HEARTBEAT: problema detectado</b>\n${report.problems.map(p => `• ${escapeHtml(p)}`).join('\n')}`);
        } else if (!key && this.activeProblems) {
            (this.deps.log ?? console.log)('[HEARTBEAT] Recuperado: sin problemas.');
            this.notify('✅ <b>HEARTBEAT: recuperado</b>\nEl bot vuelve a recibir velas y a evaluar con normalidad.');
        }
        this.activeProblems = key;

        const d = new Date(now);
        const dailyKey = d.toISOString().slice(0, 10);
        if (d.getUTCHours() === (this.deps.dailyHourUtc ?? 12) && dailyKey !== this.lastDailyKey) {
            this.lastDailyKey = dailyKey;
            this.notify(`💓 <b>Bot vivo</b> (resumen diario)\n<code>${escapeHtml(report.line.replace('[HEARTBEAT] ', '').split(' | ').join('\n'))}</code>`);
        }
        return report;
    }

    private notify(message: string) {
        try {
            Promise.resolve(this.deps.notify(message)).catch(() => {});
        } catch {
            // un aviso fallido no debe romper el heartbeat
        }
    }
}

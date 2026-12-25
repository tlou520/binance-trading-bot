// Heartbeat horario: línea de estado, detección de problemas y avisos por Telegram (uno por incidente).
import './setup-env';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { buildHeartbeat, Heartbeat, MS_1H, WsHealth } from '../src/heartbeat';

const roster = ['BTCUSDT', 'ETHUSDT'];
const NOW = Date.UTC(2026, 11, 20, 23, 2);          // 23:02 UTC
const health = (over: Partial<WsHealth> = {}): WsHealth => ({
    socketOpen: true, idleMs: 1500, reconnects: 0,
    closedKlines: { BTCUSDT: 60, ETHUSDT: 60 }, lastClosedOpenTime: {}, positions: [], ...over,
});
const status = (over: any = {}) => ({
    enabled: true, bundle_month: '2026-12', last_evaluated_hour_ms: Date.UTC(2026, 11, 20, 22),
    last_hour_by_coin_ms: { BTC: Date.UTC(2026, 11, 20, 22), ETH: Date.UTC(2026, 11, 20, 22) }, positions: {},
    last_decision: { regime: 'off', btc_reg: -0.32, btc_r24h: 0.01, threshold: 0.0192, best_coin: 'SOL', best_p72: 0.0089, actions: [] },
    ...over,
});

test('estado sano: línea completa y sin problemas', () => {
    const r = buildHeartbeat(health(), status(), roster, NOW, MS_1H);
    assert.deepEqual(r.problems, []);
    assert.match(r.line, /\[HEARTBEAT\] 2026-12-20 23:02 UTC/);
    assert.match(r.line, /BTC 60, ETH 60/);
    assert.match(r.line, /régimen off/);
    assert.match(r.line, /SOL p72 0\.89 % vs umbral 1\.92 %/);
    assert.match(r.line, /modelo 2026-12/);
});

test('detecta WS caído, monedas sin velas, evaluación atrasada y modelo de otro mes', () => {
    const r = buildHeartbeat(health({ socketOpen: false, closedKlines: { BTCUSDT: 60 } }),
        status({ last_evaluated_hour_ms: Date.UTC(2026, 11, 20, 20), bundle_month: '2026-11' }), roster, NOW, MS_1H);
    assert.equal(r.problems.length, 4);
    assert.ok(r.problems.some(p => p.includes('desconectado')));
    assert.ok(r.problems.some(p => p.includes('ETHUSDT')));
    assert.ok(r.problems.some(p => p.includes('sin evaluar')));
    assert.ok(r.problems.some(p => p.includes('multitf:retrain')));
});

test('Python sin responder es un problema', () => {
    const r = buildHeartbeat(health(), { timeout: true }, roster, NOW, MS_1H);
    assert.ok(r.problems.some(p => p.includes('no responde')));
});

test('muestra motivo de no compra, capital estimado y huecos 1m recuperados', () => {
    const r = buildHeartbeat(health(), status({
        equity_est: 600,
        gaps_recovered_1m: 2,
        last_decision: {
            regime: 'off', btc_reg: -0.32, btc_r24h: -0.04, threshold: 0.0192,
            best_coin: 'XRP', best_p72: 0.0333, no_trade_reason: 'BTC 24h <= 0 en regimen off', actions: [],
        },
    }), roster, NOW, MS_1H);
    assert.deepEqual(r.problems, []);
    assert.match(r.line, /ninguna \(BTC 24h <= 0 en regimen off\)/);
    assert.match(r.line, /capital ~600\.00 USDT/);
    assert.match(r.line, /huecos 1m recuperados: 2/);
});

test('avisa por Telegram una vez por incidente y al recuperarse', async () => {
    const sent: string[] = [];
    let ok = false;
    const hb = new Heartbeat({
        getHealth: () => health(ok ? {} : { socketOpen: false }),
        askStatus: async () => status(),
        notify: m => { sent.push(m); },
        roster, now: () => NOW, log: () => {}, warn: () => {},
    });
    await hb.beat();
    await hb.beat();
    assert.equal(sent.length, 1);
    assert.match(sent[0] ?? '', /problema detectado/);
    ok = true;
    await hb.beat();
    assert.equal(sent.length, 2);
    assert.match(sent[1] ?? '', /recuperado/);
});

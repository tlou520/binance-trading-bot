#!/usr/bin/env node
// Lanza el bot (BRAIN + HANDS con concurrently, igual que antes) y copia toda su salida a logs/bot-AAAA-MM-DD.log.
// - En la consola se ve todo igual (con colores); el archivo va sin colores y con la hora UTC al inicio de cada línea.
// - Un archivo por día UTC. Se borran solos los de más de LOG_RETENTION_DAYS días (7 por defecto) y, si la carpeta
//   pasa de LOG_MAX_TOTAL_MB (200 por defecto), los más viejos hasta bajar del tope. Un archivo que pase de
//   LOG_MAX_FILE_MB (50) se parte en bot-AAAA-MM-DD.1.log, .2.log...
// - logs/ está en .gitignore.
// Ctrl+C llega a los procesos hijos (misma consola); este proceso espera a que terminen para escribir lo último.
'use strict';
const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');

const ROOT = path.resolve(__dirname, '..');
const LOG_DIR = path.join(ROOT, 'logs');
const RETENTION_DAYS = Number(process.env.LOG_RETENTION_DAYS || 7);
const MAX_TOTAL_BYTES = Number(process.env.LOG_MAX_TOTAL_MB || 200) * 1024 * 1024;
const MAX_FILE_BYTES = Number(process.env.LOG_MAX_FILE_MB || 50) * 1024 * 1024;
const ANSI = /\x1b\[[0-9;?]*[ -\/]*[@-~]/g;

fs.mkdirSync(LOG_DIR, { recursive: true });

let currentDay = '';
let currentPart = 0;
let fd = null;
let bytes = 0;

function fileFor(day, part) {
    return path.join(LOG_DIR, part ? `bot-${day}.${part}.log` : `bot-${day}.log`);
}

function cleanup() {
    try {
        const now = Date.now();
        const files = fs.readdirSync(LOG_DIR)
            .filter(f => /^bot-\d{4}-\d{2}-\d{2}(\.\d+)?\.log$/.test(f))
            .map(f => { const p = path.join(LOG_DIR, f); const st = fs.statSync(p); return { p, mtime: st.mtimeMs, size: st.size }; })
            .sort((a, b) => a.mtime - b.mtime);
        const active = fd !== null ? fileFor(currentDay, currentPart) : '';
        let total = files.reduce((s, f) => s + f.size, 0);
        for (const f of files) {
            if (f.p === active) continue;
            const old = now - f.mtime > RETENTION_DAYS * 86_400_000;
            if (old || total > MAX_TOTAL_BYTES) {
                fs.unlinkSync(f.p);
                total -= f.size;
            }
        }
    } catch (error) {
        process.stderr.write(`[LOGS] No se pudieron limpiar logs viejos: ${error.message}\n`);
    }
}

function openFile(day) {
    if (fd !== null) fs.closeSync(fd);
    if (day !== currentDay) { currentDay = day; currentPart = 0; }
    let p = fileFor(currentDay, currentPart);
    while (fs.existsSync(p) && fs.statSync(p).size >= MAX_FILE_BYTES) p = fileFor(currentDay, ++currentPart);
    fd = fs.openSync(p, 'a');
    bytes = fs.statSync(p).size;
    cleanup();
}

function writeLine(line) {
    const stamp = new Date().toISOString();
    const day = stamp.slice(0, 10);
    if (fd === null || day !== currentDay) openFile(day);
    else if (bytes >= MAX_FILE_BYTES) { currentPart++; openFile(day); }
    const text = `${stamp} ${line.replace(ANSI, '')}\n`;
    try {
        fs.writeSync(fd, text);
        bytes += Buffer.byteLength(text);
    } catch (error) {
        process.stderr.write(`[LOGS] No se pudo escribir el log: ${error.message}\n`);
    }
}

function tee(stream, out) {
    let pending = '';
    stream.on('data', chunk => {
        out.write(chunk);
        pending += chunk.toString('utf8');
        const lines = pending.split(/\r?\n/);
        pending = lines.pop();
        for (const l of lines) writeLine(l);
    });
    stream.on('end', () => { if (pending) writeLine(pending); pending = ''; });
}

const concurrently = path.join(ROOT, 'node_modules', 'concurrently', 'dist', 'bin', 'index.js');
const args = [concurrently, '--kill-others-on-fail', '-c', 'cyan.bold,green.bold', '-n', 'BRAIN,HANDS',
    'npm run start:python', 'npm run start:node'];

writeLine(`[LOGS] ===== Arranque del bot (npm run dev) | logs en ${LOG_DIR} | retención ${RETENTION_DAYS} días, ` +
    `tope ${MAX_TOTAL_BYTES / 1048576} MB =====`);
process.stdout.write(`📝 Log del bot: ${LOG_DIR}\\bot-${currentDay}.log (se borran solos los de más de ${RETENTION_DAYS} días)\n`);

const child = spawn(process.execPath, args, {
    cwd: ROOT,
    stdio: ['inherit', 'pipe', 'pipe'],
    env: { ...process.env, FORCE_COLOR: process.env.FORCE_COLOR || '1' },
});
tee(child.stdout, process.stdout);
tee(child.stderr, process.stderr);

// Limpieza también si el bot pasa días sin cambiar de archivo
setInterval(cleanup, 3_600_000).unref();

// Ctrl+C: los hijos lo reciben directamente; aquí solo se espera a que terminen
process.on('SIGINT', () => writeLine('[LOGS] Ctrl+C recibido; esperando a que el bot se apague...'));
process.on('SIGTERM', () => child.kill('SIGTERM'));

// 'close' llega después de vaciar stdout/stderr: no se pierden las últimas líneas
child.on('close', (code, signal) => {
    writeLine(`[LOGS] ===== El bot terminó (código ${code}${signal ? `, señal ${signal}` : ''}) =====`);
    if (fd !== null) fs.closeSync(fd);
    process.exit(code ?? 1);
});

// Sincroniza LINKEDIN_ACCESS_TOKEN en el .env de la skill desde la base Neon del
// middleware de preventa (tabla oauth_tokens), donde el token vive siempre fresco.
// Uso:  node scripts/linkedin_token_sync.cjs
// Requiere: LEADSYNC_DATABASE_URL en el .env de la skill, y el repo del middleware
// en C:\Users\patra\Work\testleadsync (usa su node_modules/pg).
const fs = require('fs');
const path = require('path');

const ENV_PATH = path.join(__dirname, '..', '.env');
const PG_PATH = 'C:/Users/patra/Work/testleadsync/node_modules/pg';

const env = {};
for (const line of fs.readFileSync(ENV_PATH, 'utf8').split(/\r?\n/)) {
  const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$/i);
  if (m) env[m[1]] = m[2].replace(/^["']|["']$/g, '');
}

// Bootstrap: si faltan las claves de LinkedIn, copiarlas desde el .env del middleware
if (!env.LEADSYNC_DATABASE_URL) {
  const MW_ENV = 'C:/Users/patra/Work/testleadsync/.env';
  const mwLine = fs.readFileSync(MW_ENV, 'utf8').split(/\r?\n/).find((l) => l.startsWith('DATABASE_URL='));
  if (!mwLine) { console.error('No hay DATABASE_URL en el .env del middleware'); process.exit(1); }
  env.LEADSYNC_DATABASE_URL = mwLine.slice('DATABASE_URL='.length).replace(/^["']|["']$/g, '');
  const block = [
    '',
    '# --- LinkedIn Marketing API (campanias y gasto; ver scripts/linkedin_ads.py) ---',
    '# Base Neon del middleware de preventa: de aqui se re-sincroniza el token cuando vence',
    'LEADSYNC_DATABASE_URL=' + env.LEADSYNC_DATABASE_URL,
    'LINKEDIN_API_VERSION=202608',
    '# Cuenta publicitaria por defecto (IESL PRUEBA)',
    'LINKEDIN_AD_ACCOUNT_ID=517816687',
    '',
  ].join('\n');
  fs.appendFileSync(ENV_PATH, block);
  console.log('Claves de LinkedIn agregadas al .env de la skill.');
}

const { Client } = require(PG_PATH);
const c = new Client({ connectionString: env.LEADSYNC_DATABASE_URL, ssl: { rejectUnauthorized: false } });
c.connect()
  .then(async () => {
    const r = await c.query("SELECT payload->>'access_token' AS t FROM oauth_tokens WHERE provider='linkedin'");
    await c.end();
    if (!r.rowCount) { console.error('No hay token de LinkedIn en la base (conectar en el dashboard del middleware)'); process.exit(1); }
    const token = r.rows[0].t;
    let text = fs.readFileSync(ENV_PATH, 'utf8');
    if (/^LINKEDIN_ACCESS_TOKEN=.*$/m.test(text)) {
      text = text.replace(/^LINKEDIN_ACCESS_TOKEN=.*$/m, 'LINKEDIN_ACCESS_TOKEN=' + token);
    } else {
      text += (text.endsWith('\n') ? '' : '\n') + 'LINKEDIN_ACCESS_TOKEN=' + token + '\n';
    }
    fs.writeFileSync(ENV_PATH, text);
    console.log('LINKEDIN_ACCESS_TOKEN actualizado en el .env de la skill (no se imprime el valor).');
  })
  .catch((e) => { console.error('ERROR:', e.message); process.exit(1); });

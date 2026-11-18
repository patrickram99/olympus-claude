// Sincroniza LINKEDIN_ACCESS_TOKEN en el .env de la skill desde el proyecto
// Agente de Ventas de IESL (C:\Users\patra\Work\IESL-AgenteVentas).
//
// El token NO vive en un archivo: está en la base Postgres (Neon) del proyecto,
// tabla linkedin_auth, fila única id = 1 (access_token, refresh_token, expires_at,
// refresh_expires_at, scopes, ad_account_id, ad_account_name). La app lo renueva
// sola (getValidAccessToken en src/lib/linkedin/oauth.ts) cuando faltan <24 h.
//
// Este script:
//   1. Lee DATABASE_URL, LINKEDIN_CLIENT_ID/SECRET y LINKEDIN_API_VERSION del
//      .env.local del proyecto (no los copia al .env de la skill).
//   2. Lee access_token + expires_at de linkedin_auth (id = 1).
//   3. Si el token sigue vigente, lo copia al .env de la skill.
//      Si venció y hay refresh_token, lo renueva contra LinkedIn y guarda el nuevo
//      en la fila (único UPDATE permitido: producción depende de esa fila).
//      Si venció y no hay refresh_token: reconectar en Settings > LinkedIn de la app.
//   4. Alinea LINKEDIN_API_VERSION del .env de la skill con la del proyecto.
// Nunca imprime el token ni el client secret.
//
// Uso:  node scripts/linkedin_token_sync.cjs
// Override opcional en el .env de la skill: AGENTE_VENTAS_DIR=<ruta del proyecto>
const fs = require('fs');
const path = require('path');

const ENV_PATH = path.join(__dirname, '..', '.env');
const TOKEN_URL = 'https://www.linkedin.com/oauth/v2/accessToken';

function parseEnv(file) {
  const out = {};
  for (const line of fs.readFileSync(file, 'utf8').split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$/i);
    if (m) out[m[1]] = m[2].replace(/^["']|["']$/g, '');
  }
  return out;
}

function setEnvKey(text, key, value) {
  const re = new RegExp('^' + key + '=.*$', 'm');
  if (re.test(text)) return text.replace(re, () => key + '=' + value);
  return text + (text.endsWith('\n') ? '' : '\n') + key + '=' + value + '\n';
}

function fail(msg) { console.error('ERROR: ' + msg); process.exit(1); }

async function main() {
  const skillEnv = fs.existsSync(ENV_PATH) ? parseEnv(ENV_PATH) : {};
  const projDir = skillEnv.AGENTE_VENTAS_DIR || 'C:/Users/patra/Work/IESL-AgenteVentas';
  const projEnvPath = path.join(projDir, '.env.local');
  if (!fs.existsSync(projEnvPath)) fail('No existe ' + projEnvPath + ' (define AGENTE_VENTAS_DIR en el .env de la skill)');
  const proj = parseEnv(projEnvPath);
  if (!proj.DATABASE_URL) fail('Falta DATABASE_URL en ' + projEnvPath);

  const postgres = require(path.join(projDir, 'node_modules', 'postgres'));
  const sql = postgres(proj.DATABASE_URL, { ssl: 'require', max: 1, onnotice: () => {} });
  try {
    const rows = await sql`
      SELECT access_token, refresh_token, expires_at, ad_account_id, ad_account_name, scopes
      FROM linkedin_auth WHERE id = 1`;
    const row = rows[0];
    if (!row || !row.access_token) fail('LinkedIn no está conectado: conéctalo en Settings > LinkedIn de la app.');

    let token = row.access_token;
    let expiresAt = row.expires_at ? new Date(row.expires_at) : null;

    if (expiresAt && expiresAt.getTime() <= Date.now()) {
      if (!row.refresh_token) fail('El token venció y no hay refresh token: reconecta en Settings > LinkedIn de la app.');
      if (!proj.LINKEDIN_CLIENT_ID || !proj.LINKEDIN_CLIENT_SECRET) fail('Faltan LINKEDIN_CLIENT_ID/SECRET en ' + projEnvPath);
      const res = await fetch(TOKEN_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({
          grant_type: 'refresh_token',
          refresh_token: row.refresh_token,
          client_id: proj.LINKEDIN_CLIENT_ID,
          client_secret: proj.LINKEDIN_CLIENT_SECRET,
        }),
      });
      const t = await res.json().catch(() => ({}));
      if (!res.ok || !t.access_token) fail('LinkedIn OAuth (refresh): ' + (t.error_description || res.status));
      const now = Date.now();
      token = t.access_token;
      expiresAt = new Date(now + t.expires_in * 1000);
      // Mismo criterio que saveTokens() de la app: solo se pisa lo que LinkedIn devuelve.
      await sql`
        UPDATE linkedin_auth SET
          access_token = ${token},
          expires_at = ${expiresAt},
          refresh_token = COALESCE(${t.refresh_token ?? null}, refresh_token),
          refresh_expires_at = CASE WHEN ${t.refresh_token ?? null}::text IS NULL THEN refresh_expires_at
                                    ELSE ${new Date(now + (t.refresh_token_expires_in ?? 0) * 1000)} END,
          scopes = COALESCE(${t.scope ?? null}, scopes),
          updated_at = now()
        WHERE id = 1`;
      console.log('Token vencido: renovado con el refresh token y guardado en linkedin_auth.');
    }

    let text = fs.existsSync(ENV_PATH) ? fs.readFileSync(ENV_PATH, 'utf8') : '';
    text = setEnvKey(text, 'LINKEDIN_ACCESS_TOKEN', token);
    if (proj.LINKEDIN_API_VERSION) text = setEnvKey(text, 'LINKEDIN_API_VERSION', proj.LINKEDIN_API_VERSION);
    if (!/^LINKEDIN_AD_ACCOUNT_ID=.+$/m.test(text) && row.ad_account_id) {
      text = setEnvKey(text, 'LINKEDIN_AD_ACCOUNT_ID', row.ad_account_id);
    }
    fs.writeFileSync(ENV_PATH, text);

    const dias = expiresAt ? Math.floor((expiresAt.getTime() - Date.now()) / 86400000) : null;
    console.log('LINKEDIN_ACCESS_TOKEN actualizado en el .env de la skill (no se imprime el valor).');
    console.log('  vence: ' + (expiresAt ? expiresAt.toISOString().slice(0, 10) + ' (' + dias + ' días)' : 'sin fecha'));
    console.log('  cuenta en la app: ' + (row.ad_account_id || '-') + ' ' + (row.ad_account_name || ''));
    console.log('  scopes: ' + (row.scopes || '-'));
    console.log('  LinkedIn-Version: ' + (proj.LINKEDIN_API_VERSION || '(sin cambio)'));
  } finally {
    await sql.end({ timeout: 5 });
  }
}

main().catch((e) => fail(e.message));

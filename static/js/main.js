// Точка входа: терминальный вход -> файловый менеджер -> (выход) -> снова вход.
import * as login from './login.js';
import { startDrive, stopDrive } from './drive.js';
import { api, onAuthLost, applyTheme, getTheme } from './util.js';
import { t } from './i18n.js';

let host = 'vault';
let switching = false;

async function enter(me) {
  host = me.host || host;
  login.hide();
  startDrive(me, { onLogout: () => backToLogin() });
}

async function backToLogin(message) {
  if (switching) return;
  switching = true;
  stopDrive();
  login.reset(host, message);
  login.show();
  switching = false;
  await login.loginLoop(host);
  const r = await api('/api/me');
  await login.welcome(r.data);
  enter(r.data);
}

onAuthLost((d) => backToLogin(d && d.code === '2fa_required'
  ? t('Administrators now sign in with a code from an authenticator app. Log in to set it up.')
  : t('Session expired or was ended. Please log in again.')));

(async () => {
  applyTheme(getTheme());
  const me = await login.boot();
  if (!me) return;
  host = me.host || host;
  if (me.authed) { enter(me); return; }
  await login.loginLoop(host);
  const r = await api('/api/me');
  await login.welcome(r.data);
  enter(r.data);
})();

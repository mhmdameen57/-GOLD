// 404 page: translated like the other public pages (the Arabic text in the HTML is the fallback
// when scripts do not run).
import { boot } from '../core/boot.js';
import { getLanguage, setLanguage } from '../core/i18n.js';

await boot({ realtime: false, requireAuth: false });
document
  .querySelector('[data-lang]')
  .addEventListener('click', () => setLanguage(getLanguage() === 'ar' ? 'en' : 'ar'));

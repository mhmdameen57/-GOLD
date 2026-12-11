// Installable app (PWA): manifest, icons, service worker file, offline page, install button.
import { expect, test } from '@playwright/test';

test('every page links the manifest, and the manifest and its icons are served', async ({
  page,
  request,
}) => {
  await page.goto('/?mock=1');
  await expect(page.locator('link[rel="manifest"]')).toHaveAttribute(
    'href',
    '/manifest.webmanifest',
  );
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute('content', '#16140f');

  const res = await request.get('/manifest.webmanifest');
  expect(res.ok()).toBe(true);
  expect(res.headers()['content-type']).toContain('application/manifest+json');
  const manifest = await res.json();
  expect(manifest).toMatchObject({ display: 'standalone', start_url: '/', dir: 'rtl', lang: 'ar' });
  const sizes = manifest.icons.map((i) => `${i.sizes}:${i.purpose}`);
  expect(sizes).toEqual(['192x192:any', '512x512:any', '512x512:maskable']);
  for (const icon of [...manifest.icons, { src: '/assets/icons/apple-touch-icon.png' }]) {
    const img = await request.get(icon.src);
    expect(img.ok(), icon.src).toBe(true);
    expect(img.headers()['content-type']).toContain('image/png');
  }
});

test('the service worker never caches the API, and the offline page is served', async ({
  request,
}) => {
  const sw = await request.get('/sw.js');
  expect(sw.ok()).toBe(true);
  const code = await sw.text();
  expect(code).toContain("url.pathname.startsWith('/api/')"); // the API goes straight to the network
  expect(code).toContain('/offline.html');
  const offline = await request.get('/offline.html');
  expect(offline.ok()).toBe(true);
  expect(await offline.text()).toContain('لا يوجد اتصال بالإنترنت');
});

test('no worker on plain http (development, tests)', async ({ page }) => {
  await page.goto('/?mock=1');
  await expect(page.locator('app-shell')).toHaveAttribute('data-ready', '');
  expect(await page.evaluate(() => navigator.serviceWorker.getRegistrations())).toHaveLength(0);
});

test('the install button appears only when the browser offers the app', async ({
  page,
  isMobile,
}) => {
  await page.goto('/?mock=1');
  await expect(page.locator('app-shell')).toHaveAttribute('data-ready', '');
  if (isMobile) await page.getByRole('button', { name: 'فتح القائمة' }).click();
  const install = page.locator('.install-btn');
  await expect(install).toBeHidden();
  await page.evaluate(() => {
    window.__prompted = 0;
    window.__installPrompt = {
      prompt: () => {
        window.__prompted += 1;
      },
      userChoice: Promise.resolve({ outcome: 'accepted' }),
    };
    document.dispatchEvent(new Event('installready'));
  });
  await expect(install).toBeVisible();
  await expect(install).toHaveText('تثبيت التطبيق');
  await install.click();
  await expect(install).toBeHidden(); // the offer is used once
  expect(await page.evaluate(() => window.__prompted)).toBe(1);
});

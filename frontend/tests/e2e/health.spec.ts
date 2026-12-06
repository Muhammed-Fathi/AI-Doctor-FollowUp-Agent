import { expect, test } from '@playwright/test';

// Network fixtures exercise the browser UI only, not the running backend.
test('synthetic doctor login and pending workflow', async ({ page }) => {
  await page.route('**/api/v1/auth/login', route => route.fulfill({json: {access_token:'synthetic-fixture', expires_at:'2030-01-01T00:00:00Z', user:{id:'demo',username:'doctor',display_name:'Demo Doctor',role:'doctor',patient_id:null,timezone:'UTC'}}}));
  await page.route('**/api/v1/doctor/patients', route => route.fulfill({json:{items:[],next_cursor:null}}));
  await page.goto('/');
  await expect(page.getByText('Not for clinical use.')).toBeVisible();
  await page.getByLabel('Username').fill('doctor');
  await page.getByLabel('Password').fill('synthetic-password');
  await page.getByRole('button',{name:'Sign in'}).click();
  await expect(page.getByText('Welcome back, Demo Doctor')).toBeVisible();
  await page.getByRole('button',{name:/Agent workflow/}).click();
  await expect(page.getByText('Agent workflow is unavailable')).toBeVisible();
});

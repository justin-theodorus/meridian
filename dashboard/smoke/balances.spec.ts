import { randomUUID } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { post, signIn } from './session.ts'

// The stack's fake ECB always serves the rates of tests/ecb_daily.xml.
test('balances are shown for the Account and for all Accounts in SGD', async ({ page }) => {
  await signIn(page)
  const { id } = await post<{ id: string }>(page, '/v1/accounts', { venue: 'simulator' })
  for (const [asset, amount] of [
    ['IDR', '5000000'],
    ['USDT', '200'],
  ]) {
    await post(
      page,
      `/v1/accounts/${id}/cash-movements`,
      { kind: 'deposit', asset, amount },
      { 'Idempotency-Key': randomUUID() },
    )
  }
  await page.reload()
  await page.goto(`/#/accounts/${id}/overview`)
  await page.getByRole('link', { name: 'Balances' }).click()

  const table = (name: string) => page.getByRole('region', { name })
  const total = page.getByRole('group', { name: 'All Accounts in SGD' })
  await expect(table('This Account').getByRole('row', { name: /IDR/ })).toContainText('5,000,000')
  await expect(table('This Account').getByRole('row', { name: /USDT/ })).toContainText('200')
  await expect(table('All Accounts by Asset').getByRole('row', { name: /IDR/ })).toContainText(
    '0.0000704934',
  )
  await expect(table('All Accounts by Asset').getByRole('row', { name: /USDT/ })).toContainText(
    'Assumed to be 1.00 USD',
  )
  await expect(total).toContainText(/[\d,]+\.\d\d SGD/)
  await expect(total).toContainText('ECB reference rates of 1 Dec 2026')
  await expect(page.getByRole('alert')).toContainText('Old exchange rates')
})

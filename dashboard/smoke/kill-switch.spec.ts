import { randomUUID } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { post, signIn } from './session.ts'

test('the Kill switch cancels open Orders after a confirmation, until it is released', async ({
  page,
}) => {
  await signIn(page)
  const { id } = await post<{ id: string }>(page, '/v1/accounts', { venue: 'simulator' })
  // The page knows a new Account only once it has read the list again.
  await page.reload()
  await page.goto(`/#/accounts/${id}/overview`)
  const control = page.getByRole('group', { name: 'Kill switch', exact: true })
  const openOrders = page.getByRole('region', { name: 'Open Orders' })
  await expect(control).toContainText('Kill switch: released')
  // Far below the fake market's best bid of 100, so that it stays open.
  await post(
    page,
    `/v1/accounts/${id}/orders`,
    { symbol: 'BTCUSDT', side: 'BUY', type: 'LIMIT', price: '50', quantity: '0.1' },
    { 'Idempotency-Key': randomUUID() },
  )
  await expect(openOrders).toContainText('ACCEPTED')

  await control.getByRole('button', { name: 'Engage Kill switch' }).click()
  // By text, because the dialog hides the rest of the page from roles.
  await expect(page.getByText('Kill switch: released')).toBeVisible()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Engage' }).click()
  await expect(control).toContainText('Kill switch: engaged since')
  await expect(openOrders).toContainText('No open Orders')

  await control.getByRole('button', { name: 'Release Kill switch' }).click()
  await page.getByRole('alertdialog').getByRole('button', { name: 'Release' }).click()
  await expect(control).toContainText('Kill switch: released')
})

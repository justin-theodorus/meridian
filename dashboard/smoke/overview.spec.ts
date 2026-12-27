import { randomUUID } from 'node:crypto'
import { expect, type Page, test } from '@playwright/test'
import { post, signIn } from './session.ts'

// The stack's fake market always has the best bid at 100 and the best ask at 101.
test('an Account is followed live, on its own, for as long as the User is signed in', async ({
  page,
}) => {
  const problems: string[] = []
  page.on('pageerror', (error) => problems.push(error.message))
  page.on('console', (message) => {
    if (message.text().includes('Content Security Policy')) {
      problems.push(message.text())
    }
  })
  const table = (name: string) => page.getByRole('region', { name })
  const rows = (name: string) => table(name).getByRole('row', { name: /BTCUSDT/ })

  await page.goto('/')
  await page.getByLabel('Username').fill('nobody')
  await page.getByLabel('Password').fill('wrong')
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByRole('alert')).toHaveText('Wrong username or password')
  await signIn(page)
  const traded = await newAccount(page)
  const idle = await newAccount(page)
  await page.reload()
  await pickAccount(page, traded)
  await expect(page.getByRole('status')).toHaveText('Live')
  await expect(table('Positions')).toContainText('No positions')
  await page.evaluate(() => (document.title = 'not reloaded'))

  await submitOrder(page, traded, '50')
  await expect(rows('Open Orders')).toContainText('ACCEPTED')
  await submitOrder(page, traded, '101')
  await expect(rows('Recent fills')).toContainText('101')
  await expect(rows('Positions')).toContainText('0.1')
  await expect(page.getByRole('group', { name: 'P&L today' })).toContainText('-0.05')
  await expect(rows('Open Orders')).toHaveCount(1)
  await expect(page).toHaveTitle('not reloaded')

  await pickAccount(page, idle)
  await expect(page.getByRole('status')).toHaveText('Live')
  await expect(table('Positions')).toContainText('No positions')
  await expect(page.getByText('BTCUSDT')).toHaveCount(0)
  await pickAccount(page, traded)
  await expect(rows('Recent fills')).toContainText('101')

  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByLabel('Username')).toBeVisible()
  await page.reload()
  await expect(page.getByLabel('Username')).toBeVisible()
  expect(problems).toEqual([])
})

async function newAccount(page: Page): Promise<string> {
  const { id } = await post<{ id: string }>(page, '/v1/accounts', { venue: 'simulator' })
  return id
}

async function pickAccount(page: Page, accountId: string) {
  await page.getByRole('combobox', { name: 'Account' }).click()
  await page.getByRole('option', { name: accountId.slice(0, 8) }).click()
}

async function submitOrder(page: Page, accountId: string, price: string) {
  await post(
    page,
    `/v1/accounts/${accountId}/orders`,
    { symbol: 'BTCUSDT', side: 'BUY', type: 'LIMIT', price, quantity: '0.1' },
    { 'Idempotency-Key': randomUUID() },
  )
}

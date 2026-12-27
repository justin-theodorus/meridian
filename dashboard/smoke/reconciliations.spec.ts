import { expect, test } from '@playwright/test'
import { post, signIn } from './session.ts'

// The stack has no external Venue, so it can only show that there is nothing to reconcile.
test('an Account on the Simulator offers no Reconciliation', async ({ page }) => {
  await signIn(page)
  const { id } = await post<{ id: string }>(page, '/v1/accounts', { venue: 'simulator' })
  await page.reload()
  await page.goto(`/#/accounts/${id}/overview`)
  await page.getByRole('link', { name: 'Reconciliations' }).click()

  await expect(page.getByText('Nothing to reconcile')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Pull from the Venue' })).toHaveCount(0)
})

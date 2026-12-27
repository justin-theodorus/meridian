import { expect, type Page } from '@playwright/test'

/** Sign in through the form as the User that the stack was given. */
export async function signIn(page: Page) {
  await page.goto('/')
  await page.getByLabel('Username').fill(required('DASHBOARD_USERNAME'))
  await page.getByLabel('Password').fill(required('DASHBOARD_PASSWORD'))
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible()
}

/** Send a request from the page itself, with its session cookie and its origin. */
export async function post<T>(
  page: Page,
  path: string,
  body: unknown,
  headers: Record<string, string> = {},
): Promise<T> {
  const answer = await page.evaluate(
    async ([url, content, more]) => {
      const response = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...more },
        body: content,
      })
      return { status: response.status, text: await response.text() }
    },
    [path, JSON.stringify(body), headers] as const,
  )
  expect(answer.status, answer.text).toBe(201)
  return JSON.parse(answer.text)
}

function required(name: string): string {
  const value = process.env[name]
  if (!value) {
    throw new Error(`${name} is not set`)
  }
  return value
}

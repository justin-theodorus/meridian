import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { afterEach } from 'vitest'

afterEach(() => {
  cleanup()
  window.location.hash = ''
})

// jsdom has neither, and the Select needs both.
Element.prototype.hasPointerCapture = () => false
Element.prototype.scrollIntoView = () => undefined

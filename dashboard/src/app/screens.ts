import type { LucideIcon } from 'lucide-react'
import type { ComponentType } from 'react'

/**
 * What `src/screens/<name>/index.ts` exports as `screen`. The directory's name becomes its path, and
 * its link appears in the header, so a new screen changes no file outside its own directory.
 */
export interface Screen {
  title: string
  icon: LucideIcon
  /** Its place in the navigation. The first one opens after sign-in. */
  order: number
  /** Shown for one Account, which `useAccount` gives. It is remounted for another one. */
  Component: ComponentType
}

export interface ScreenAtPath extends Screen {
  path: string
}

const modules = import.meta.glob<{ screen: Screen }>('../screens/*/index.ts', { eager: true })

export const screens: readonly ScreenAtPath[] = Object.entries(modules)
  .map(([file, { screen }]) => ({ ...screen, path: file.split('/').at(-2) ?? '' }))
  .sort((a, b) => a.order - b.order)

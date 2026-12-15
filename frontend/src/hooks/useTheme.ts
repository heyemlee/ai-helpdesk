import { useEffect, useState } from 'react'

const KEY = 'helpdesk.theme'
export type Theme = 'light' | 'dark'
export type Appearance = Theme | 'system'

export function useTheme() {
  const [appearance, set] = useState<Appearance>(() => {
    const saved = localStorage.getItem(KEY)
    return saved === 'system' || saved === 'dark' ? saved : 'light'
  })
  const [dark, setDark] = useState(() => matchMedia('(prefers-color-scheme: dark)').matches)
  const theme: Theme = appearance === 'system' ? dark ? 'dark' : 'light' : appearance
  useEffect(() => {
    const media = matchMedia('(prefers-color-scheme: dark)')
    const sync = () => setDark(media.matches)
    sync()
    media.addEventListener('change', sync)
    return () => media.removeEventListener('change', sync)
  }, [])
  useEffect(() => { document.documentElement.dataset.theme = theme }, [theme])
  const setAppearance = (value: Appearance) => {
    localStorage.setItem(KEY, value)
    set(value)
  }
  return { theme, appearance, setAppearance, toggle: () => setAppearance(theme === 'dark' ? 'light' : 'dark') }
}

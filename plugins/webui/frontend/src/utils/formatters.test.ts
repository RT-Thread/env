import { describe, expect, it } from 'vitest'
import { pluginPopoutUrl } from './formatters'

describe('plugin popout URLs', () => {
  it('keeps the current origin and host query preferences', () => {
    const url = new URL(pluginPopoutUrl('org.example.plugin', 'http://127.0.0.1:49152/?view=documentation&theme=dark'))
    expect(url.origin).toBe('http://127.0.0.1:49152')
    expect(url.searchParams.get('plugin')).toBe('org.example.plugin')
    expect(url.searchParams.get('popout')).toBe('1')
    expect(url.searchParams.get('view')).toBeNull()
    expect(url.searchParams.get('theme')).toBe('dark')
  })
})

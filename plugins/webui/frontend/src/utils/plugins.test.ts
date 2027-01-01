import { describe, expect, it } from 'vitest'
import { iconMap } from '../constants'
import type { EnvPlugin } from '../types/api'
import { hostBackendContext, iconFor, isSidebarResident, sidebarEntries } from './plugins'

function plugin(id: string, extra: Partial<EnvPlugin> = {}): EnvPlugin {
  return {
    id,
    name: id,
    version: '1.0.0',
    description: '',
    author: { name: 'test' },
    enabled: true,
    sidebar: false,
    commands: [],
    permissions: [],
    granted_permissions: [],
    compatibility_issues: [],
    signing_status: 'signed',
    ...extra,
  }
}

function webuiPlugin(id: string, extra: Partial<EnvPlugin> = {}): EnvPlugin {
  return plugin(id, {
    webui: { entry: 'frontend/index.html', icon: 'tools' },
    ...extra,
  })
}

describe('hostBackendContext', () => {
  it('returns browser-ready HTTP and WebSocket endpoints', () => {
    expect(hostBackendContext({
      base: '/plugin-assets/token/org.example.demo/',
      backend: {
        http_base: '/plugin-assets/token/org.example.demo/backend/',
        websocket_base: '/plugin-assets/token/org.example.demo/backend/',
      },
    }, 'http://127.0.0.1:49152/')).toEqual({
      httpBase: '/plugin-assets/token/org.example.demo/backend/',
      websocketBase: 'ws://127.0.0.1:49152/plugin-assets/token/org.example.demo/backend/',
    })
  })

  it('uses secure WebSocket transport for an HTTPS host', () => {
    expect(hostBackendContext({
      base: '/plugin-assets/token/org.example.demo/',
      backend: {
        http_base: '/backend/',
        websocket_base: '/backend/',
      },
    }, 'https://env.example/')).toMatchObject({
      websocketBase: 'wss://env.example/backend/',
    })
  })

  it('returns no backend for WebUI-only plugins', () => {
    expect(hostBackendContext({ base: '/plugin-assets/token/org.example.demo/', backend: null }, 'http://env/')).toBeNull()
  })
})

describe('plugin icons', () => {
  it('resolves the manifest icon through the shared icon helper', () => {
    const plugin = { webui: { entry: 'frontend/index.html', icon: 'shield-check' } }
    expect(iconFor(plugin)).toBe(iconMap['shield-check'])
    expect(iconFor(plugin)).toBe(iconFor(plugin))
  })

  it('uses the same fallback for plugins without a known icon', () => {
    const plugin = { webui: { entry: 'frontend/index.html', icon: 'unknown-icon' } }
    expect(iconFor(plugin)).toBe(iconFor({ webui: { entry: 'frontend/index.html', icon: 'puzzle' } }))
  })

  it('falls back to the default component until an image asset URL is available', () => {
    expect(iconFor({
      webui: { entry: 'frontend/index.html', icon: { type: 'svg', path: 'frontend/icon.svg' } },
    })).toBe(iconFor({}))
  })
})

describe('sidebar entries', () => {
  it('reads residency from the saved plugin preference', () => {
    expect(isSidebarResident({ sidebar: true })).toBe(true)
    expect(isSidebarResident({ sidebar: false })).toBe(false)
    expect(isSidebarResident({ webui: { entry: 'frontend/index.html' } })).toBe(false)
    expect(isSidebarResident(null)).toBe(false)
  })

  it('shows only plugins whose saved preference is enabled', () => {
    const entries = sidebarEntries([
      webuiPlugin('plain'),
      plugin('cli-only', { sidebar: true }),
      webuiPlugin('pinned', { sidebar: true }),
    ])
    expect(entries.map((item) => item.id)).toEqual(['pinned'])
  })

  it('skips disabled plugins even when their preference is enabled', () => {
    const entries = sidebarEntries([
      webuiPlugin('enabled', { sidebar: true }),
      webuiPlugin('disabled', { sidebar: true, enabled: false }),
    ])
    expect(entries.map((item) => item.id)).toEqual(['enabled'])
  })

  it('temporarily removes detached plugins and restores their order', () => {
    const pinned = webuiPlugin('pinned', { sidebar: true })
    const plain = webuiPlugin('plain')
    const pinnedTwo = webuiPlugin('pinned-two', { sidebar: true })
    const plugins = [pinned, plain, pinnedTwo]
    expect(sidebarEntries(plugins).map((item) => item.id)).toEqual(['pinned', 'pinned-two'])
    expect(sidebarEntries(plugins, ['pinned']).map((item) => item.id)).toEqual(['pinned-two'])
    expect(sidebarEntries(plugins, ['pinned-two', 'plain']).map((item) => item.id)).toEqual(['pinned'])
    expect(sidebarEntries(plugins, []).map((item) => item.id)).toEqual(['pinned', 'pinned-two'])
  })
})

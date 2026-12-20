import { onBeforeUnmount, onMounted, ref } from 'vue'

export const PLUGIN_WINDOW_CHANNEL = 'env-plugin-windows'
const CLOSED_POLL_INTERVAL = 300
const LIVENESS_TIMEOUT = 2500

type PluginWindowAction = 'ready' | 'closed' | 'sync-request' | 'close-request' | 'focus-request' | 'ping' | 'pong'

interface PluginWindowMessage {
  type: 'env.plugin-window'
  action: PluginWindowAction
  pluginId: string
}

function createChannel(): BroadcastChannel | undefined {
  if (typeof BroadcastChannel === 'undefined') return undefined
  try {
    return new BroadcastChannel(PLUGIN_WINDOW_CHANNEL)
  } catch {
    return undefined
  }
}

function isPluginWindowMessage(value: unknown): value is PluginWindowMessage {
  if (!value || typeof value !== 'object') return false
  const message = value as Partial<PluginWindowMessage>
  return message.type === 'env.plugin-window'
    && typeof message.pluginId === 'string'
    && ['ready', 'closed', 'sync-request', 'close-request', 'focus-request', 'ping', 'pong'].includes(message.action || '')
}

function windowTarget(pluginId: string): string {
  return `env-plugin-window-${pluginId.replace(/[^a-zA-Z0-9_.-]/g, '_')}`
}

export function popoutFeatures(): string {
  const screenWidth = globalThis.screen?.availWidth || 1280
  const screenHeight = globalThis.screen?.availHeight || 900
  const width = Math.min(1280, Math.max(960, Math.round(screenWidth * 0.72)))
  const height = Math.min(900, Math.max(680, Math.round(screenHeight * 0.78)))
  return `popup=yes,width=${width},height=${height},resizable=yes,scrollbars=yes`
}

export interface HostPluginWindows {
  detachedPluginIds: ReturnType<typeof ref<Set<string>>>
  open: (pluginId: string, url: string) => boolean
  prepare: (pluginId: string) => 'existing' | 'created' | false
  commit: (pluginId: string, url: string) => boolean
  cancel: (pluginId: string) => void
  focus: (pluginId: string) => boolean
  has: (pluginId: string) => boolean
  close: (pluginId: string) => void
  closeAll: () => void
  pluginIds: () => string[]
  dispose: () => void
}

export function useHostPluginWindows(
  enabled = true,
  onReady?: (pluginId: string) => void,
): HostPluginWindows {
  const detachedPluginIds = ref<Set<string>>(new Set())
  const windows = new Map<string, Window>()
  const restoreTimers = new Map<string, number>()
  const lastSeen = new Map<string, number>()
  let timer: number | undefined
  let disposed = false
  const channel = enabled ? createChannel() : undefined

  function existingWindow(pluginId: string): Window | null {
    const win = windows.get(pluginId)
    if (win && !win.closed) return win
    if (win) restore(pluginId)
    return null
  }

  function setDetached(pluginId: string, detached: boolean) {
    const next = new Set(detachedPluginIds.value)
    if (detached) next.add(pluginId)
    else next.delete(pluginId)
    detachedPluginIds.value = next
    updatePolling()
  }

  function cancelRestoreTimer(pluginId: string) {
    const handle = restoreTimers.get(pluginId)
    if (handle !== undefined) {
      window.clearTimeout(handle)
      restoreTimers.delete(pluginId)
    }
  }

  function restore(pluginId: string) {
    cancelRestoreTimer(pluginId)
    windows.delete(pluginId)
    lastSeen.delete(pluginId)
    setDetached(pluginId, false)
  }

  function scheduleRestore(pluginId: string) {
    if (windows.has(pluginId)) return
    cancelRestoreTimer(pluginId)
    const handle = window.setTimeout(() => {
      restoreTimers.delete(pluginId)
      restore(pluginId)
    }, 1500)
    restoreTimers.set(pluginId, handle)
  }

  function pollClosedWindows() {
    const now = Date.now()
    if (channel && detachedPluginIds.value.size) {
      channel.postMessage({ type: 'env.plugin-window', action: 'ping', pluginId: '' } satisfies PluginWindowMessage)
    }
    for (const [pluginId, win] of windows.entries()) {
      if (win.closed) {
        restore(pluginId)
      } else {
        lastSeen.set(pluginId, now)
      }
    }
    for (const pluginId of detachedPluginIds.value) {
      if (windows.has(pluginId)) continue
      const seen = lastSeen.get(pluginId) || 0
      if (now - seen > LIVENESS_TIMEOUT) restore(pluginId)
    }
  }

  function updatePolling() {
    if (disposed) return
    const active = windows.size > 0 || detachedPluginIds.value.size > 0
    if (active && timer === undefined) {
      timer = window.setInterval(pollClosedWindows, CLOSED_POLL_INTERVAL)
    } else if (!active && timer !== undefined) {
      window.clearInterval(timer)
      timer = undefined
    }
  }

  function registerReady(pluginId: string, source?: Window | null) {
    cancelRestoreTimer(pluginId)
    lastSeen.set(pluginId, Date.now())
    if (source) windows.set(pluginId, source)
    setDetached(pluginId, true)
    onReady?.(pluginId)
  }

  function handleWindowMessage(event: MessageEvent) {
    if (disposed || event.origin !== window.location.origin) return
    if (!isPluginWindowMessage(event.data) || event.data.action !== 'ready') return
    const source = event.source as (Window & { window?: unknown }) | null
    if (!source || source.window !== source) return
    const win = source as Window
    let trusted = false
    try {
      trusted = win.opener === window && websiteWindowTop(win) === win
    } catch {
      trusted = false
    }
    if (!trusted) return
    registerReady(event.data.pluginId, win)
  }

  function websiteWindowTop(win: Window): unknown {
    try {
      return win.top
    } catch {
      return null
    }
  }

  if (channel) {
    channel.onmessage = (event: MessageEvent) => {
      if (disposed || !isPluginWindowMessage(event.data)) return
      if (event.data.action === 'ready') {
        registerReady(event.data.pluginId)
      } else if (event.data.action === 'pong') {
        if (event.data.pluginId) lastSeen.set(event.data.pluginId, Date.now())
      } else if (event.data.action === 'closed') {
        // A reload also fires pagehide. A held window is checked through
        // win.closed; otherwise liveness pings decide when to restore.
        if (windows.has(event.data.pluginId)) pollClosedWindows()
      }
    }
    channel.postMessage({ type: 'env.plugin-window', action: 'sync-request', pluginId: '' } satisfies PluginWindowMessage)
  }
  if (enabled && typeof window !== 'undefined') {
    window.addEventListener('message', handleWindowMessage)
  }

  function knownDetached(pluginId: string): boolean {
    return detachedPluginIds.value.has(pluginId)
  }

  function focus(pluginId: string): boolean {
    const win = existingWindow(pluginId)
    if (win) {
      win.focus()
      return true
    }
    if (knownDetached(pluginId)) {
      channel?.postMessage({ type: 'env.plugin-window', action: 'focus-request', pluginId } satisfies PluginWindowMessage)
      return true
    }
    return false
  }

  function prepare(pluginId: string): 'existing' | 'created' | false {
    if (existingWindow(pluginId) || knownDetached(pluginId)) {
      focus(pluginId)
      return 'existing'
    }
    if (typeof window === 'undefined') return false
    const win = window.open('', windowTarget(pluginId), popoutFeatures())
    if (!win) return false
    windows.set(pluginId, win)
    lastSeen.set(pluginId, Date.now())
    updatePolling()
    return 'created'
  }

  function commit(pluginId: string, url: string): boolean {
    const win = existingWindow(pluginId)
    if (!win) return false
    try {
      win.location.replace(url)
    } catch {
      win.location.href = url
    }
    win.focus()
    lastSeen.set(pluginId, Date.now())
    setDetached(pluginId, true)
    return true
  }

  function cancel(pluginId: string) {
    const win = windows.get(pluginId)
    windows.delete(pluginId)
    if (win && !win.closed) {
      try {
        win.close()
      } catch {
        // The reserved window may already be navigating or closed by the browser.
      }
    }
    setDetached(pluginId, false)
  }

  function open(pluginId: string, url: string): boolean {
    if (focus(pluginId)) return true
    if (typeof window === 'undefined') return false
    const win = window.open(url, windowTarget(pluginId), popoutFeatures())
    if (!win) return false
    windows.set(pluginId, win)
    lastSeen.set(pluginId, Date.now())
    setDetached(pluginId, true)
    return true
  }

  function close(pluginId: string) {
    const win = existingWindow(pluginId)
    if (win) {
      try {
        win.close()
      } catch {
        // The browser may keep the window alive; the popout also handles close-request.
      }
      if (win.closed) {
        restore(pluginId)
        return
      }
    }
    channel?.postMessage({ type: 'env.plugin-window', action: 'close-request', pluginId } satisfies PluginWindowMessage)
    if (!win) scheduleRestore(pluginId)
  }

  function closeAll() {
    const ids = new Set([...windows.keys(), ...detachedPluginIds.value])
    for (const pluginId of ids) close(pluginId)
  }

  function pluginIds(): string[] {
    return Array.from(new Set([...windows.keys(), ...detachedPluginIds.value]))
  }

  function dispose() {
    disposed = true
    if (timer !== undefined) {
      window.clearInterval(timer)
      timer = undefined
    }
    restoreTimers.forEach((handle) => window.clearTimeout(handle))
    restoreTimers.clear()
    lastSeen.clear()
    if (enabled && typeof window !== 'undefined') {
      window.removeEventListener('message', handleWindowMessage)
    }
    if (channel) {
      channel.onmessage = null
      channel.close()
    }
  }

  return {
    detachedPluginIds,
    open,
    prepare,
    commit,
    cancel,
    focus,
    has: (pluginId: string) => Boolean(existingWindow(pluginId)),
    close,
    closeAll,
    pluginIds,
    dispose,
  }
}

export function usePopoutWindow(pluginId: string) {
  const source = pluginId ? createChannel() : undefined

  function announce(action: PluginWindowAction) {
    source?.postMessage({ type: 'env.plugin-window', action, pluginId } satisfies PluginWindowMessage)
  }

  function handleMessage(event: MessageEvent) {
    if (!isPluginWindowMessage(event.data)) return
    if (event.data.action === 'sync-request') {
      announceReady()
    } else if (event.data.action === 'ping') {
      announce('pong')
    } else if (event.data.action === 'focus-request' && event.data.pluginId === pluginId) {
      window.focus()
    } else if (event.data.action === 'close-request' && (event.data.pluginId === pluginId || event.data.pluginId === '*')) {
      window.close()
    }
  }

  function handlePageHide() {
    announce('closed')
  }

  function announceReady() {
    announce('ready')
    try {
      window.opener?.postMessage(
        { type: 'env.plugin-window', action: 'ready', pluginId } satisfies PluginWindowMessage,
        window.location.origin,
      )
    } catch {
      // The opener may be closed or still navigating after a host refresh.
    }
  }

  onMounted(() => {
    if (!pluginId) return
    if (source) source.onmessage = handleMessage
    announceReady()
    window.addEventListener('pagehide', handlePageHide)
    window.addEventListener('pageshow', announceReady)
  })

  onBeforeUnmount(() => {
    if (!pluginId) return
    window.removeEventListener('pagehide', handlePageHide)
    window.removeEventListener('pageshow', announceReady)
    announce('closed')
    if (source) {
      source.onmessage = null
      source.close()
    }
  })
}

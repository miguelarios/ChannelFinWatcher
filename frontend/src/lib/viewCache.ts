/**
 * Remembers what the views last loaded, so that a tab opened again shows it at
 * once instead of a blank page. It is never a reason not to load: every view
 * still asks the server each time it is opened and replaces what is shown.
 *
 * Whoever changes channels or the schedule calls `forgetViews()`, so data that
 * is known to be outdated is not shown.
 */
type ViewName = 'channels' | 'dashboard' | 'scheduler'

// Older data would mislead more than a short loading state does
const MAX_AGE_MS = 5 * 60 * 1000

const views = new Map<ViewName, { data: unknown; savedAt: number }>()
let changes = 0

export function recallView<T>(name: ViewName): T | null {
  const view = views.get(name)
  if (!view || Date.now() - view.savedAt > MAX_AGE_MS) return null
  return view.data as T
}

export function rememberView(name: ViewName, data: unknown) {
  views.set(name, { data, savedAt: Date.now() })
}

export function forgetViews() {
  views.clear()
  changes++
}

/**
 * Goes up with every `forgetViews()`. If it differs before and after a request,
 * the answer may be older than the change and must be loaded again.
 */
export function changeCount(): number {
  return changes
}

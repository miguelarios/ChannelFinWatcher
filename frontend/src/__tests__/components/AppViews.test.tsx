import React from 'react'
import { render, screen, waitFor, fireEvent, act, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import '@testing-library/jest-dom'
import { App } from '../../components/App'

/**
 * Switching between the views, and typing in them: what is requested, what is
 * shown while a request is open, and which channels are rendered again.
 */

// The icons of the memoized parts, counted to see what React renders again
const mockRenders = { rows: 0, cards: 0 }
jest.mock('lucide-react', () => {
  const actual = jest.requireActual('lucide-react')
  return {
    ...actual,
    EditIcon: () => {
      mockRenders.rows++
      return null
    },
    VideoIcon: () => {
      mockRenders.cards++
      return null
    },
  }
})

interface FakeChannel {
  id: number
  name: string
  url: string
  limit: number
  enabled: boolean
  metadata_status: string
}

let server: { channels: FakeChannel[]; cron: string }
let requests: string[]
let held: { path: string; answer: () => void }[] | null // set to hold back GET answers

const makeChannel = (id: number, name: string): FakeChannel => ({
  id, name, url: `https://www.youtube.com/@${name.replace(' ', '')}`, limit: 10, enabled: true, metadata_status: 'pending',
})

function answerFor(path: string, method: string, body: any): unknown {
  const id = Number(path.match(/channels\/(\d+)/)?.[1])
  if (method === 'DELETE') {
    server.channels = server.channels.filter((c) => c.id !== id)
    return { message: 'Channel deleted' }
  }
  if (method === 'PUT' && id) {
    server.channels = server.channels.map((c) => (c.id === id ? { ...c, ...body } : c))
    return server.channels.find((c) => c.id === id)
  }
  if (method === 'POST' && path === '/api/v1/channels') {
    const added = { ...makeChannel(99, 'Added One'), url: body.url }
    server.channels = [...server.channels, added]
    return added
  }
  if (method === 'POST' && path === '/api/v1/scheduler/schedule') {
    server.cron = body.cron_expression
    return { human_readable: 'new schedule', next_5_runs: [] }
  }
  const enabled = server.channels.filter((c) => c.enabled).length
  if (path === '/api/v1/channels') return { channels: server.channels, total: server.channels.length, enabled }
  if (path === '/api/v1/dashboard') {
    return {
      disk: null,
      totals: { channels: server.channels.length, enabled_channels: enabled, videos: 0, storage_bytes: 0 },
      channels: server.channels.map((c) => ({ ...c, video_count: 1, storage_bytes: 1 })),
    }
  }
  if (path === '/api/v1/scheduler/status') return { scheduler_enabled: true, cron_schedule: server.cron }
  if (path.startsWith('/api/v1/scheduler/validate')) return { valid: true, next_5_runs: [], human_readable: 'ok' }
  if (path === '/api/v1/settings/default-video-limit') return { limit: 10 }
  return {}
}

const open = (name: string) => fireEvent.click(within(screen.getByRole('banner')).getByRole('button', { name }))
const requested = (request: string) => requests.filter((r) => r === request).length
const release = async () => {
  const waiting = held ?? []
  held = null
  await act(async () => waiting.forEach(({ answer }) => answer()))
}

beforeEach(() => {
  server = { channels: [makeChannel(1, 'First One'), makeChannel(2, 'Second One')], cron: '0 */6 * * *' }
  requests = []
  held = null
  global.fetch = jest.fn((path: string, options?: RequestInit) => {
    const method = options?.method ?? 'GET'
    requests.push(`${method} ${path}`)
    // Like a real server: the answer is made now, but may arrive later
    const body = JSON.stringify(answerFor(path, method, options?.body ? JSON.parse(String(options.body)) : {}))
    const response = { ok: true, status: 200, json: async () => JSON.parse(body) }
    if (!held || method !== 'GET') return Promise.resolve(response)
    return new Promise((resolve) => held!.push({ path, answer: () => resolve(response) }))
  }) as jest.Mock
})

describe('Requests per view', () => {
  it('asks for the channels once when the Channels view opens, and not on the dashboard', async () => {
    render(<App />)
    await screen.findByText('First One')
    expect(requested('GET /api/v1/dashboard')).toBe(1)
    expect(requested('GET /api/v1/channels')).toBe(0)

    open('Channels')
    await screen.findByText('First One')
    expect(requested('GET /api/v1/channels')).toBe(1)
  })

  it('shows the scheduler as inactive in both views if no channel is enabled', async () => {
    server.channels.forEach((c) => (c.enabled = false))
    render(<App />)
    expect(await screen.findByText('No enabled channels')).toBeInTheDocument()
    open('Channels')
    expect(await screen.findByText('No enabled channels')).toBeInTheDocument()
  })
})

describe('Opening a view again', () => {
  const visitBoth = async () => {
    render(<App />)
    await screen.findByText('First One')
    open('Channels')
    await screen.findByText('First One')
  }

  it('shows the last data at once and replaces it with a fresh answer', async () => {
    await visitBoth()

    for (const view of ['Dashboard', 'Channels']) {
      held = []
      requests = []
      open(view)
      expect(screen.getByText('First One')).toBeInTheDocument() // nothing was answered yet
      expect(screen.getByText('Every 6 hours')).toBeInTheDocument()
      expect(requested(view === 'Dashboard' ? 'GET /api/v1/dashboard' : 'GET /api/v1/channels')).toBe(1)
      await release()

      // Changed elsewhere, e.g. in another browser
      server.channels = [makeChannel(3, `New ${view}`), ...server.channels]
      open('History')
      open(view)
      expect(await screen.findByText(`New ${view}`)).toBeInTheDocument()
    }
  })

  it('does not show data older than five minutes', async () => {
    await visitBoth()
    const now = Date.now()
    jest.spyOn(Date, 'now').mockReturnValue(now + 6 * 60 * 1000)
    held = []
    open('Dashboard')
    expect(screen.queryByText('First One')).not.toBeInTheDocument()
    expect(screen.getByText('Loading dashboard...')).toBeInTheDocument()
    ;(Date.now as jest.Mock).mockRestore()
  })

  it('does not show a deleted channel on the dashboard', async () => {
    await visitBoth()
    fireEvent.click(screen.getAllByTitle('More actions')[0])
    fireEvent.click(screen.getByText('Delete channel'))
    fireEvent.click(await screen.findByRole('button', { name: /^delete/i }))
    await waitFor(() => expect(screen.queryByText('First One')).not.toBeInTheDocument())

    held = []
    open('Dashboard')
    expect(screen.queryByText('First One')).not.toBeInTheDocument()
    await release()
    expect(await screen.findByText('Second One')).toBeInTheDocument()
    expect(screen.queryByText('First One')).not.toBeInTheDocument()
  })

  it('keeps an added channel and a changed limit when returning before the server answers', async () => {
    await visitBoth()
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('YouTube Channel URL'), 'https://www.youtube.com/@added')
    await user.click(screen.getByRole('button', { name: /add channel for monitoring/i }))
    await screen.findByText('Added One')
    fireEvent.click(screen.getAllByTitle('Edit limit')[0])
    const input = screen.getByDisplayValue('10')
    fireEvent.change(input, { target: { value: '15' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await screen.findByText('Limit: 15')

    open('History')
    held = []
    open('Channels')
    expect(screen.getByText('Added One')).toBeInTheDocument()
    expect(screen.getByText('Limit: 15')).toBeInTheDocument()
  })

  it('does not reuse the channel list after a toggle on the dashboard', async () => {
    await visitBoth()
    open('Dashboard')
    fireEvent.click((await screen.findAllByTitle('Disable monitoring'))[0])
    await screen.findByTitle('Enable monitoring')

    held = []
    open('Channels')
    expect(screen.queryByText('First One')).not.toBeInTheDocument()
    await release()
    expect(await screen.findByText('First One')).toBeInTheDocument()
  })

  it('does not reuse the scheduler status after the schedule was changed', async () => {
    await visitBoth()
    open('Settings')
    const input = await screen.findByDisplayValue('0 */6 * * *')
    fireEvent.change(input, { target: { value: '0 0 * * *' } })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: /save schedule/i })))

    held = []
    open('Dashboard')
    expect(screen.queryByText('Every 6 hours')).not.toBeInTheDocument()
    await release()
    expect(await screen.findByText('Daily at midnight')).toBeInTheDocument()
  })

  it('does not bring a deleted channel back with an answer from before the deletion', async () => {
    await visitBoth()
    open('Dashboard')
    held = []
    open('Channels') // this list is answered with both channels, but arrives late
    fireEvent.click(screen.getAllByTitle('More actions')[0])
    fireEvent.click(screen.getByText('Delete channel'))
    fireEvent.click(await screen.findByRole('button', { name: /^delete/i }))
    await waitFor(() => expect(screen.queryByText('First One')).not.toBeInTheDocument())

    requests = []
    await release()
    await waitFor(() => expect(requested('GET /api/v1/channels')).toBe(1)) // loaded again
    expect(screen.queryByText('First One')).not.toBeInTheDocument()
    expect(screen.getByText('Second One')).toBeInTheDocument()
  })

  it('keeps the last data and shows the error if the server cannot be reached', async () => {
    await visitBoth()
    ;(global.fetch as jest.Mock).mockRejectedValue(new Error('Failed to fetch'))
    jest.spyOn(console, 'error').mockImplementation(() => {})
    open('Dashboard')
    expect((await screen.findAllByText('Failed to fetch')).length).toBeGreaterThan(0)
    expect(screen.getByText('First One')).toBeInTheDocument()
    ;(console.error as jest.Mock).mockRestore()
  })
})

describe('Channels are not rendered again', () => {
  it('when the refreshed channel list has no changes', async () => {
    render(<App />)
    open('Channels')
    await screen.findByText('First One')
    open('History')
    held = []
    open('Channels')
    const before = mockRenders.rows
    await release()
    expect(requested('GET /api/v1/channels')).toBe(3) // the History view asks as well
    expect(mockRenders.rows).toBe(before)
  })

  it('while typing in the add-channel form', async () => {
    render(<App />)
    open('Channels')
    await screen.findByText('First One')
    const before = mockRenders.rows
    expect(before).toBeGreaterThan(0)
    await userEvent.type(screen.getByLabelText('YouTube Channel URL'), 'youtube.com/@x')
    expect(mockRenders.rows).toBe(before)
  })

  it('while typing in the dashboard search, which still filters', async () => {
    render(<App />)
    await screen.findByText('First One')
    const before = mockRenders.cards
    expect(before).toBeGreaterThan(0)
    await userEvent.type(screen.getByLabelText('Search channels'), 'first')
    expect(mockRenders.cards).toBe(before)
    expect(screen.queryByText('Second One')).not.toBeInTheDocument()
  })
})

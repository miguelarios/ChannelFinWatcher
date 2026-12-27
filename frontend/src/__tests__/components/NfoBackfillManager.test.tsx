import React from 'react'
import { act, fireEvent, render, screen } from '@testing-library/react'
import '@testing-library/jest-dom'
import { NfoBackfillManager } from '../../components/NfoBackfillManager'

/**
 * NfoBackfillManager tests, with responses in the shape the backend sends
 * (nfo_backfill_service.get_status and GET /nfo/backfill/needed).
 */

const idle = {
  running: false,
  paused: false,
  current_channel_id: null as number | null,
  current_channel_name: null as string | null,
  total_channels: 0,
  channels_processed: 0,
  channels_remaining: 0,
  files_created: 0,
  files_skipped: 0,
  files_failed: 0,
  started_at: null as string | null,
}

let needed: number
let status: typeof idle
let onPost: Record<string, () => void>
let posts: string[]

const reply = (body: object) => Promise.resolve({ ok: true, json: () => Promise.resolve(body) })

const busy = (change: Partial<typeof idle> = {}) => ({
  ...idle,
  running: true,
  current_channel_id: 2,
  current_channel_name: 'Second Channel',
  total_channels: 4,
  channels_processed: 1,
  channels_remaining: 3,
  files_created: 21,
  files_skipped: 5,
  started_at: '2026-01-01T00:00:00',
  ...change,
})
const done = busy({ running: false, current_channel_name: null, channels_processed: 4, files_created: 84 })

async function open() {
  render(<NfoBackfillManager />)
  await act(async () => {})
}

async function click(name: RegExp) {
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name }))
  })
}

const poll = () => act(async () => { jest.advanceTimersByTime(2000) })

beforeEach(() => {
  jest.useFakeTimers()
  localStorage.clear()
  needed = 4
  status = idle
  onPost = {}
  posts = []
  global.fetch = jest.fn((url: string, options?: RequestInit) => {
    const action = url.split('/').pop() as string
    if (options?.method === 'POST') {
      posts.push(action)
      onPost[action]?.()
      return reply({})
    }
    return action === 'needed'
      ? reply({ channels_needing_backfill: needed, message: '' })
      : reply(status)
  }) as jest.Mock
})

afterEach(() => {
  jest.useRealTimers()
})

describe('NfoBackfillManager', () => {
  it('runs through start, progress, pause, resume and done', async () => {
    await open()
    expect(screen.getByText('4 channels need NFO files generated')).toBeInTheDocument()

    onPost.start = () => { status = busy() }
    await click(/start backfill/i)
    expect(screen.queryByText(/need NFO files generated/)).not.toBeInTheDocument()
    expect(screen.getByText('Channel 1 of 4')).toBeInTheDocument()
    expect(screen.getByText('25%')).toBeInTheDocument()
    expect(screen.getByText('Second Channel')).toBeInTheDocument()
    expect(screen.getByText('Skipped:').parentElement).toHaveTextContent('Skipped: 5')

    // The current channel is finished first, then the job stops running
    onPost.pause = () => { status = busy({ paused: true }) }
    await click(/pause/i)
    expect(screen.getByText(/click resume to continue/i)).toBeInTheDocument()
    status = busy({ running: false, paused: true, current_channel_name: null, channels_processed: 2 })
    needed = 2
    await poll()
    expect(screen.getByText('Channel 2 of 4')).toBeInTheDocument()
    expect(screen.queryByText(/need NFO files generated/)).not.toBeInTheDocument()
    expect(screen.queryByText(/backfill complete/)).not.toBeInTheDocument()

    onPost.resume = () => { status = busy({ channels_processed: 2 }) }
    await click(/resume/i)
    status = done
    needed = 0
    await poll()
    expect(screen.getByText('NFO backfill complete: 4 channels, 84 files created')).toBeInTheDocument()
    expect(screen.queryByText(/Generating NFO files/)).not.toBeInTheDocument()
    expect(posts).toEqual(['start', 'pause', 'resume'])
  })

  it('announces a backfill that is done before the first status request', async () => {
    await open()
    onPost.start = () => { status = done; needed = 0 }
    await click(/start backfill/i)
    expect(screen.getByText(/NFO backfill complete: 4 channels/)).toBeInTheDocument()
    expect(screen.queryByText(/need NFO files generated/)).not.toBeInTheDocument()
  })

  it('shows a paused backfill again after the page was left', async () => {
    status = busy({ running: false, paused: true })
    await open()
    expect(screen.getByRole('button', { name: /resume/i })).toBeInTheDocument()
  })

  it('does not call a backfill that broke off complete', async () => {
    await open()
    onPost.start = () => { status = busy({ running: false }) }
    await click(/start backfill/i)
    expect(screen.getByText(/stopped after 1 of 4 channels/)).toBeInTheDocument()
    expect(screen.queryByText(/backfill complete/)).not.toBeInTheDocument()
  })

  it('shows nothing when no channel needs NFO files, also after an earlier backfill', async () => {
    needed = 0
    status = done
    await open()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
    expect(screen.queryByText(/backfill complete/)).not.toBeInTheDocument()
  })

  it('stays dismissed until no channel needs NFO files any more', async () => {
    await open()
    await act(async () => { fireEvent.click(screen.getByTitle('Dismiss')) })
    expect(screen.queryByText(/need NFO files generated/)).not.toBeInTheDocument()
    expect(localStorage.getItem('nfo_backfill_dismissed')).toBe('true')
    needed = 0
    await open()
    expect(localStorage.getItem('nfo_backfill_dismissed')).toBeNull()
  })
})

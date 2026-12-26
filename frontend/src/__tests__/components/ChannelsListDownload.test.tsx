import React from 'react'
import { act, fireEvent, render, screen } from '@testing-library/react'
import '@testing-library/jest-dom'
import { ChannelsList } from '../../components/ChannelsList'

/**
 * "Download recent videos" must not hold a connection until the download ends
 * (browsers allow six per host), but still has to report the final result.
 */

const channels = [1, 2, 3].map((id) => ({
  id,
  url: `https://www.youtube.com/@c${id}`,
  name: `Channel ${id}`,
  limit: 10,
  enabled: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
  metadata_status: 'completed',
}))

const json = (data: unknown, status = 200) => ({
  ok: status < 400,
  status,
  json: () => Promise.resolve(data),
})

type Reply = () => unknown
let start: Reply
let active: Reply
let history: Record<number, Reply>
let inFlight: number
let maxInFlight: number

const urls = (part: string) =>
  (global.fetch as jest.Mock).mock.calls.map(([url]) => url as string).filter((url) => url.includes(part))

const advance = (ms: number) => act(async () => { await jest.advanceTimersByTimeAsync(ms) })

const clickDownload = async (index: number) => {
  fireEvent.click(screen.getAllByTitle('More actions')[index])
  fireEvent.click(screen.getByText('Download recent videos'))
  await advance(0)
}

const renderList = () =>
  render(
    <ChannelsList channels={channels} selectedChannelId={null} onSelectChannel={jest.fn()} onRemoveChannel={jest.fn()} />
  )

describe('ChannelsList background download', () => {
  beforeEach(() => {
    jest.useFakeTimers()
    inFlight = maxInFlight = 0
    start = () => json({ success: null, status: 'started', last_history_id: 7 })
    active = () => json({ active: [], count: 0, manual_pending: [] })
    history = {}
    global.fetch = jest.fn(async (url: string) => {
      const match = url.match(/channels\/(\d+)\/download-history/)
      if (url.endsWith('/download?background=true')) return start()
      maxInFlight = Math.max(maxInFlight, ++inFlight)
      await Promise.resolve()
      inFlight--
      return match ? history[Number(match[1])]() : active()
    }) as jest.Mock
  })
  afterEach(() => jest.useRealTimers())

  it('waits while the backend lists the download, then reports it and stops polling', async () => {
    renderList()
    active = () => json({ manual_pending: [1] })
    await clickDownload(0)

    expect(urls('background=true')).toEqual(['/api/v1/channels/1/download?background=true'])
    expect(screen.getByRole('status')).toHaveTextContent('Download started for Channel 1')

    // Quick at first, then every 3 seconds
    await advance(10000)
    expect(urls('downloads/active')).toHaveLength(10)
    await advance(6000)
    expect(urls('downloads/active')).toHaveLength(12)
    expect(urls('download-history')).toHaveLength(0)

    // Cannot be started again meanwhile
    fireEvent.click(screen.getAllByTitle('More actions')[0])
    expect(screen.getByText('Download recent videos')).toBeDisabled()

    active = () => json({ manual_pending: [] })
    history[1] = () => json([{ id: 8, status: 'completed', videos_downloaded: 3 }])
    await advance(3000)
    expect(screen.getByText('Successfully downloaded 3 videos for Channel 1')).toBeInTheDocument()
    expect(screen.getByText('Download recent videos')).toBeEnabled()

    const calls = (fetch as jest.Mock).mock.calls.length
    await advance(60000)
    expect(fetch).toHaveBeenCalledTimes(calls)
  })

  it.each([
    ['only an older record', [{ id: 7, status: 'completed', videos_downloaded: 9 }]],
    ['a record left as running', [{ id: 8, status: 'running', videos_downloaded: 0 }]],
    ['no record', []],
  ])('tells the user when a restart dropped the download (%s)', async (_, runs) => {
    renderList()
    history[1] = () => json(runs)
    await clickDownload(0)
    await advance(3000)
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Download for Channel 1 was interrupted by a restart. Please start it again'
    )
  })

  it('shows a queued download as success and a failed run as error', async () => {
    renderList()
    start = () => json({ success: null, status: 'queued', position: 1, last_history_id: null })
    history[2] = () => json([{ id: 1, status: 'failed', error_message: 'Channel is private' }])
    await clickDownload(1)
    expect(screen.getByText('Download queued for Channel 2')).toBeInTheDocument()

    await advance(3000)
    expect(screen.getByText('Download failed for Channel 2: Channel is private')).toBeInTheDocument()
  })

  it('shows a quick result after a second', async () => {
    renderList()
    history[1] = () => json([{ id: 8, status: 'completed', videos_downloaded: 0 }])
    await clickDownload(0)
    await advance(1000)
    expect(screen.getByText('No new videos to download for Channel 1')).toBeInTheDocument()
  })

  it('polls several channels over one connection and reports all results', async () => {
    renderList()
    history = {
      1: () => json([{ id: 8, status: 'completed', videos_downloaded: 1 }]),
      2: () => json([{ id: 9, status: 'completed', videos_downloaded: 0 }]),
      3: () => json({ detail: 'Channel not found' }, 404),
    }
    for (const index of [0, 1, 2]) await clickDownload(index)
    await advance(3000)

    expect(maxInFlight).toBe(1)
    expect(
      screen.getByText('Successfully downloaded 1 video for Channel 1. No new videos to download for Channel 2')
    ).toBeInTheDocument()
    await advance(60000)
    expect(urls('download-history')).toHaveLength(3)
  })

  it('keeps polling after connection errors', async () => {
    renderList()
    active = () => { throw new TypeError('Failed to fetch') }
    await clickDownload(0)
    await advance(3000)
    active = () => json({ detail: 'Backend service unavailable' }, 500)
    await advance(3000)
    active = () => json({ manual_pending: [] })
    history[1] = () => json([{ id: 8, status: 'completed', videos_downloaded: 0 }])
    await advance(3000)
    expect(screen.getByText('No new videos to download for Channel 1')).toBeInTheDocument()
  })

  it('gives up after two minutes without any answer', async () => {
    renderList()
    active = () => { throw new TypeError('Failed to fetch') }
    await clickDownload(0)
    await advance(120000)
    expect(screen.getByRole('alert')).toHaveTextContent('Lost connection to the server')
    await advance(60000)
    expect(urls('downloads/active')).toHaveLength(46)
  })

  it('stops on unmount', async () => {
    const { unmount } = renderList()
    active = () => json({ manual_pending: [1] })
    await clickDownload(0)
    await advance(3000)
    unmount()
    expect(jest.getTimerCount()).toBe(0)
  })

  it('does nothing when the start is answered after unmount', async () => {
    let answer: (value: unknown) => void = () => {}
    start = () => new Promise((resolve) => { answer = resolve })
    const { unmount } = renderList()
    await clickDownload(0)
    unmount()
    answer(json({ status: 'started', last_history_id: 7 }))
    await advance(60000)
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(jest.getTimerCount()).toBe(0)
  })

  it('reports a rejected request', async () => {
    renderList()
    start = () => json({ detail: 'Channel is disabled' }, 400)
    await clickDownload(0)
    expect(screen.getByText('Failed to start download: Channel is disabled')).toBeInTheDocument()
    await advance(60000)
    expect(urls('download-history')).toHaveLength(0)
  })
})

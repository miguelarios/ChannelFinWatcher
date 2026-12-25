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
    history = {}
    global.fetch = jest.fn(async (url: string) => {
      const match = url.match(/channels\/(\d+)\/download-history/)
      if (!match) return start()
      maxInFlight = Math.max(maxInFlight, ++inFlight)
      await Promise.resolve()
      inFlight--
      return history[Number(match[1])]()
    }) as jest.Mock
  })
  afterEach(() => jest.useRealTimers())

  it('reports the start, then the result of the new run only, then stops polling', async () => {
    renderList()
    history[1] = () => json([{ id: 7, status: 'completed', videos_downloaded: 9 }])
    await clickDownload(0)

    expect(urls('background=true')).toEqual(['/api/v1/channels/1/download?background=true'])
    expect(screen.getByText('Download started for Channel 1')).toBeInTheDocument()

    await advance(3000) // still the record of an earlier run
    history[1] = () => json([{ id: 8, status: 'running', videos_downloaded: 0 }])
    await advance(3000)
    expect(screen.queryByText(/Successfully/)).not.toBeInTheDocument()

    history[1] = () => json([{ id: 8, status: 'completed', videos_downloaded: 3 }])
    await advance(3000)
    expect(screen.getByText('Successfully downloaded 3 videos for Channel 1')).toBeInTheDocument()

    const polls = urls('download-history').length
    await advance(60000)
    expect(urls('download-history')).toHaveLength(polls)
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
    history[1] = () => { throw new TypeError('Failed to fetch') }
    await clickDownload(0)
    await advance(3000)
    history[1] = () => json({ detail: 'Backend service unavailable' }, 500)
    await advance(3000)
    history[1] = () => json([{ id: 8, status: 'completed', videos_downloaded: 0 }])
    await advance(3000)
    expect(screen.getByText('No new videos to download for Channel 1')).toBeInTheDocument()
  })

  it('stops on unmount', async () => {
    const { unmount } = renderList()
    history[1] = () => json([])
    await clickDownload(0)
    await advance(3000)
    unmount()
    await advance(60000)
    expect(urls('download-history')).toHaveLength(1)
  })

  it('gives up when no result ever comes', async () => {
    renderList()
    history[1] = () => json([])
    await clickDownload(0)
    await advance(2 * 60 * 60 * 1000 + 6000)
    const polls = urls('download-history').length
    await advance(60000)
    expect(urls('download-history')).toHaveLength(polls)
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

import type { NextApiRequest, NextApiResponse } from 'next'
import download from '@/pages/api/v1/channels/[id]/download'
import downloadHistory from '@/pages/api/v1/channels/[id]/download-history'
import { fetchBackend } from '@/lib/apiClient'

jest.mock('@/lib/apiClient', () => ({
  fetchBackend: jest.fn(),
  formatApiError: jest.fn(() => ({ error: 'boom', timedOut: true })),
}))

const mockRes = () => {
  const res = { setHeader: jest.fn() } as unknown as NextApiResponse
  res.status = jest.fn(() => res)
  res.json = jest.fn(() => res)
  return res
}
const req = (method: string, query: object) => ({ method, query }) as unknown as NextApiRequest

describe('channel download proxies', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    ;(fetchBackend as jest.Mock).mockResolvedValue({ status: 200, data: [] })
  })

  it('forwards background=true with the short timeout', async () => {
    await download(req('POST', { id: '4', background: 'true' }), mockRes())
    expect(fetchBackend).toHaveBeenCalledWith('/api/v1/channels/4/download?background=true', {
      method: 'POST',
      operationType: 'standard',
    })
  })

  it('keeps the long timeout for the synchronous default', async () => {
    await download(req('POST', { id: '4' }), mockRes())
    expect(fetchBackend).toHaveBeenCalledWith('/api/v1/channels/4/download', {
      method: 'POST',
      operationType: 'download',
    })
  })

  it('proxies the download history and maps errors', async () => {
    const res = mockRes()
    await downloadHistory(req('GET', { id: '4', limit: '1' }), res)
    expect(fetchBackend).toHaveBeenCalledWith('/api/v1/channels/4/download-history?limit=1')
    expect(res.status).toHaveBeenCalledWith(200)

    ;(fetchBackend as jest.Mock).mockRejectedValue(new Error('timeout'))
    await downloadHistory(req('GET', { id: '4' }), res)
    expect(res.status).toHaveBeenLastCalledWith(504)

    await downloadHistory(req('POST', { id: '4' }), res)
    expect(res.status).toHaveBeenLastCalledWith(405)
  })
})

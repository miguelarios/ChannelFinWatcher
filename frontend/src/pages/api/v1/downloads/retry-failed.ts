import type { NextApiRequest, NextApiResponse } from 'next'
import { fetchBackend, formatApiError } from '@/lib/apiClient'

/**
 * API route proxy for retrying all failed downloads.
 *
 * The backend only queues them and answers at once.
 */
export default async function handler(
  req: NextApiRequest,
  res: NextApiResponse
) {
  const { channel_id: channelId } = req.query

  if (req.method !== 'POST') {
    res.setHeader('Allow', ['POST'])
    return res.status(405).json({ detail: 'Method Not Allowed' })
  }

  try {
    const query = channelId ? `?channel_id=${encodeURIComponent(String(channelId))}` : ''
    const { status, data } = await fetchBackend(`/api/v1/downloads/retry-failed${query}`, {
      method: 'POST',
    })

    res.status(status).json(data)
  } catch (error) {
    const errorResponse = formatApiError(error, 'Retry')
    res.status(errorResponse.timedOut ? 504 : 500).json(errorResponse)
  }
}

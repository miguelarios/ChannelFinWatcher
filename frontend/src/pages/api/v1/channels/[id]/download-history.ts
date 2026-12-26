import type { NextApiRequest, NextApiResponse } from 'next'
import { fetchBackend, formatApiError } from '@/lib/apiClient'

/**
 * API route proxy for a channel's download runs (newest first).
 *
 * The channel list polls this to learn how a background download ended.
 */
export default async function handler(
  req: NextApiRequest,
  res: NextApiResponse
) {
  const { id, limit } = req.query

  if (req.method !== 'GET') {
    res.setHeader('Allow', ['GET'])
    res.status(405).json({ detail: 'Method Not Allowed' })
    return
  }

  try {
    const query = limit ? `?limit=${encodeURIComponent(String(limit))}` : ''
    const { status, data } = await fetchBackend(`/api/v1/channels/${id}/download-history${query}`)

    res.status(status).json(data)
  } catch (error) {
    const errorResponse = formatApiError(error, 'Download history')
    res.status(errorResponse.timedOut ? 504 : 500).json(errorResponse)
  }
}

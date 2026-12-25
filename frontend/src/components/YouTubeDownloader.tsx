import React, { useState, useEffect, useCallback } from 'react'
import {
  AlertCircleIcon,
  PlusIcon,
} from 'lucide-react'
import { DownloadResults } from './DownloadResults'
import { ChannelsList, Channel } from './ChannelsList'
import { SchedulerStatusWidget } from './SchedulerStatusWidget'
import { changeCount, forgetViews, recallView, rememberView } from '@/lib/viewCache'

/**
 * Props for YouTubeDownloader component
 */
interface YouTubeDownloaderProps {
  onNavigateToSettings?: () => void
}

/**
 * Main component for adding and managing YouTube channels for monitoring.
 *
 * This component implements Story 1: Add Channel via Web UI
 * - Provides form for entering YouTube channel URLs
 * - Validates input and calls backend API for channel creation
 * - Displays existing channels in card format
 * - Handles duplicate channel detection and error messaging
 *
 * Also includes Story 007 - FE-002:
 * - Displays scheduler status widget for at-a-glance monitoring
 * - Provides quick access to scheduler configuration
 *
 * Key Features:
 * - Multiple YouTube URL format support (/@handle, /channel/UC..., etc.)
 * - Real-time form validation
 * - Loading states during API calls
 * - Channel list management (add/remove)
 * - Error handling with user-friendly messages
 * - Scheduler status monitoring with auto-refresh
 */
export function YouTubeDownloader({ onNavigateToSettings }: YouTubeDownloaderProps) {
  const [channelUrl, setChannelUrl] = useState('')
  const [videoCount, setVideoCount] = useState(10)
  const [defaultVideoLimit, setDefaultVideoLimit] = useState(10)
  const [useDefaultLimit, setUseDefaultLimit] = useState(true)
  const [isLoading, setIsLoading] = useState(false)
  const [error, setError] = useState('')
  const [success, setSuccess] = useState('')
  const [hasSubmitted, setHasSubmitted] = useState(false)
  const [cachedChannels] = useState(() => recallView<Channel[]>('channels'))
  const [channels, setChannels] = useState<Channel[]>(cachedChannels ?? [])
  const [channelsLoaded, setChannelsLoaded] = useState(cachedChannels !== null)
  const [selectedChannelId, setSelectedChannelId] = useState<number | null>(null)
  const [downloadingNewChannel, setDownloadingNewChannel] = useState<Channel | null>(null)

  /**
   * Client-side URL validation for basic YouTube URL format checking.
   * Note: More comprehensive validation happens on the backend via yt-dlp.
   * 
   * @param url - The URL to validate
   * @returns true if URL appears to be a YouTube URL
   */
  const isValidYouTubeUrl = (url: string) => {
    return url.includes('youtube.com/@') || 
           url.includes('youtube.com/channel/') || 
           url.includes('youtube.com/c/') ||
           url.includes('youtube.com/user/') ||
           url.includes('youtu.be')
  }

  // Load existing channels and default settings when component mounts
  useEffect(() => {
    loadChannels()
    loadDefaultVideoLimit()
  }, [])

  // Also keeps the user's own changes, which are applied to `channels` directly
  useEffect(() => {
    if (channelsLoaded) rememberView('channels', channels)
  }, [channels, channelsLoaded])

  /**
   * Load existing channels from the backend on component initialization.
   *
   * Deliberately not gated on /api/health: 'degraded' reports operational
   * problems (disk nearly full, a missed scheduled run) while the channel
   * API still works, and gating on 'healthy' hid the whole list.
   */
  const loadChannels = async (): Promise<void> => {
    try {
      const changesBefore = changeCount()
      const channelsResponse = await fetch('/api/v1/channels')
      if (channelsResponse.ok) {
        const channelsData = await channelsResponse.json()
        if (changesBefore !== changeCount()) return loadChannels()
        const loaded: Channel[] = channelsData.channels || []
        // Usually nothing changed since the last visit: do not render the list twice
        setChannels((shown) => (JSON.stringify(shown) === JSON.stringify(loaded) ? shown : loaded))
        setChannelsLoaded(true)
      }
    } catch (error) {
      console.error('Failed to load channels:', error)
      // Fail silently on initial load - user can still add channels
    }
  }

  /**
   * Load the default video limit setting from the backend (User Story 3).
   * 
   * This function integrates the global default setting into the channel
   * creation form, allowing users to see what the default will be and
   * choose whether to use it or specify a custom limit.
   * 
   * Integration Points:
   * - Fetches current default from settings API
   * - Pre-populates form with default value
   * - Updates radio button labels to show current default
   * - Gracefully handles API failures (keeps hardcoded fallback)
   * 
   * UX Benefits:
   * - Users see what default they're getting
   * - Clear indication of "recommended" option
   * - Form initializes with sensible default value
   */
  const loadDefaultVideoLimit = async () => {
    try {
      const response = await fetch('/api/v1/settings/default-video-limit')
      if (response.ok) {
        const data = await response.json()
        setDefaultVideoLimit(data.limit)
        setVideoCount(data.limit) // Initialize form with default
      }
    } catch (error) {
      console.error('Failed to load default video limit:', error)
      // Keep using hardcoded default of 10 if API fails
    }
  }

  /**
   * Handle form submission for adding a new YouTube channel.
   * 
   * Workflow:
   * 1. Validate form inputs (URL format, required fields)
   * 2. Check for client-side duplicates (basic URL comparison)
   * 3. Call backend API to extract channel metadata and store
   * 4. Update UI with new channel or display error message
   * 
   * @param e - Form submission event
   */
  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setError('')
    setSuccess('')
    setHasSubmitted(true)

    // Basic form validation
    if (!channelUrl) {
      setError('Please enter a YouTube channel URL')
      return
    }

    if (!isValidYouTubeUrl(channelUrl)) {
      setError('Please enter a valid YouTube channel URL')
      return
    }

    // Client-side duplicate check (basic URL comparison)
    // Note: Backend does more thorough duplicate checking via channel_id
    const channelExists = channels.some((channel) => 
      channel.url.toLowerCase() === channelUrl.toLowerCase()
    )
    if (channelExists) {
      setError('This channel has already been added')
      return
    }

    setIsLoading(true)

    try {
      // Call backend API to add channel
      // User Story 3 Integration: Only send custom limit, let backend apply default
      // US-015: quality_preset is omitted so the backend applies the global
      // default quality setting (sending 'best' here would override it)
      const requestBody: any = {
        url: channelUrl,
        enabled: true
      }
      
      // Only include limit if user explicitly chose a custom value
      // If useDefaultLimit is true, we omit the limit field entirely,
      // which tells the backend to apply the current global default
      if (!useDefaultLimit) {
        requestBody.limit = videoCount
      }
      
      const response = await fetch('/api/v1/channels', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(requestBody),
      })

      if (response.ok) {
        // Channel successfully added
        const newChannel = await response.json()
        forgetViews()
        setChannels(prevChannels => [...prevChannels, newChannel])
        setSelectedChannelId(newChannel.id)
        setChannelUrl('') // Clear form

        // The backend only starts the first download if the metadata was loaded
        const downloading = newChannel.metadata_status === 'completed'
        setDownloadingNewChannel(downloading ? newChannel : null)
        setSuccess(
          `Successfully added channel: ${newChannel.name}` +
            (downloading ? '. Its recent videos are being downloaded in the background' : '')
        )
        
        // Auto-hide success message after 5 seconds
        setTimeout(() => {
          setSuccess('')
        }, 5000)
      } else {
        // Handle API error responses
        const errorData = await response.json()
        setError(errorData.detail || 'Failed to add channel')
      }
    } catch (error) {
      console.error('Error adding channel:', error)
      setError('Network error: Failed to connect to server')
    } finally {
      setIsLoading(false)
    }
  }

  // ChannelsList is memoized so that typing in the form does not render every
  // channel again. That needs handlers that stay the same between renders.
  const handleSelectChannel = useCallback((channelId: number) => {
    setSelectedChannelId(channelId)
  }, [])

  const handleRemoveChannel = useCallback((channelId: number) => {
    forgetViews()
    // Only update local state - actual deletion is handled by ChannelsList component
    setChannels(prevChannels => 
      prevChannels.filter(channel => channel.id !== channelId)
    )
    setSelectedChannelId(selectedId => (selectedId === channelId ? null : selectedId))
  }, [])

  const handleUpdateChannel = useCallback((channelId: number, updates: Partial<Channel>) => {
    forgetViews()
    setChannels(prevChannels =>
      prevChannels.map(channel =>
        channel.id === channelId
          ? { ...channel, ...updates, updated_at: new Date().toISOString() }
          : channel
      )
    )
  }, [])

  return (
    <div className="space-y-6 max-w-3xl mx-auto">
      {/* Scheduler Status Widget (Story 007 - FE-002) */}
      <SchedulerStatusWidget
        hasChannels={!channelsLoaded || channels.some((channel) => channel.enabled)}
        onNavigateToSettings={onNavigateToSettings}
      />

      {/* Main Channel Management Card */}
      <div className="bg-white rounded-lg shadow-md p-6">
        <h2 className="text-xl font-semibold mb-6">
          Add YouTube Channels for Monitoring
        </h2>
      
      <form onSubmit={handleSubmit} className="space-y-4 mb-8">
        <h3 className="text-lg font-medium mb-4">Add New Channel</h3>
        
        <div>
          <label
            htmlFor="channel-url"
            className="block text-sm font-medium text-gray-700 mb-1"
          >
            YouTube Channel URL
          </label>
          <input
            id="channel-url"
            type="text"
            value={channelUrl}
            onChange={(e) => setChannelUrl(e.target.value)}
            placeholder="https://www.youtube.com/@ChannelName"
            className={`w-full px-4 py-2 border rounded-md focus:ring-2 focus:ring-red-500 focus:outline-none ${
              hasSubmitted && (!channelUrl || !isValidYouTubeUrl(channelUrl)) 
                ? 'border-red-500' 
                : 'border-gray-300'
            }`}
          />
        </div>

        <div>
          <label className="block text-sm font-medium text-gray-700 mb-3">
            Number of Recent Videos to Keep
          </label>
          
          {/* Default/Custom Toggle */}
          <div className="space-y-3">
            <label className="flex items-center">
              <input
                type="radio"
                name="limitType"
                checked={useDefaultLimit}
                onChange={() => {
                  setUseDefaultLimit(true)
                  setVideoCount(defaultVideoLimit)
                }}
                className="h-4 w-4 text-red-600 border-gray-300 focus:ring-red-500"
              />
              <span className="ml-2 text-sm text-gray-700">
                Use default ({defaultVideoLimit} videos)
                <span className="text-gray-500 ml-1">- Recommended</span>
              </span>
            </label>
            
            <label className="flex items-start">
              <input
                type="radio"
                name="limitType"
                checked={!useDefaultLimit}
                onChange={() => setUseDefaultLimit(false)}
                className="h-4 w-4 text-red-600 border-gray-300 focus:ring-red-500 mt-0.5"
              />
              <div className="ml-2 flex-1">
                <span className="text-sm text-gray-700">Custom limit</span>
                {!useDefaultLimit && (
                  <input
                    type="number"
                    min="1"
                    max="100"
                    value={videoCount}
                    onChange={(e) => setVideoCount(parseInt(e.target.value))}
                    className="block w-full mt-1 px-3 py-2 border border-gray-300 rounded-md focus:ring-2 focus:ring-red-500 focus:outline-none text-sm"
                    placeholder="Enter custom limit (1-100)"
                  />
                )}
              </div>
            </label>
          </div>
          
          <p className="mt-2 text-xs text-gray-500">
            The default can be changed in Settings. Custom limits override the default for this channel only.
          </p>
        </div>

        {error && (
          <div className="flex items-center text-red-500 text-sm">
            <AlertCircleIcon className="h-4 w-4 mr-1" />
            <span>{error}</span>
          </div>
        )}

        {success && (
          <div className="flex items-center text-green-600 text-sm">
            <span>{success}</span>
          </div>
        )}

        <button
          type="submit"
          disabled={isLoading}
          className="w-full bg-red-600 hover:bg-red-700 text-white font-medium py-2 px-4 rounded-md transition duration-200 flex items-center justify-center disabled:bg-red-400"
        >
          {isLoading ? (
            <>
              <svg
                className="animate-spin -ml-1 mr-2 h-5 w-5 text-white"
                xmlns="http://www.w3.org/2000/svg"
                fill="none"
                viewBox="0 0 24 24"
              >
                <circle
                  className="opacity-25"
                  cx="12"
                  cy="12"
                  r="10"
                  stroke="currentColor"
                  strokeWidth="4"
                />
                <path
                  className="opacity-75"
                  fill="currentColor"
                  d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
                />
              </svg>
              Adding Channel...
            </>
          ) : (
            <>
              <PlusIcon className="mr-2 h-5 w-5" />
              Add Channel for Monitoring
            </>
          )}
        </button>
      </form>

      {channels.length > 0 && (
        <div className="mb-8 border-t pt-6">
          <ChannelsList
            channels={channels}
            selectedChannelId={selectedChannelId}
            newChannel={downloadingNewChannel}
            onSelectChannel={handleSelectChannel}
            onRemoveChannel={handleRemoveChannel}
            onUpdateChannel={handleUpdateChannel}
          />
        </div>
      )}

        {/* Note: For Story 1, we only show channel addition success, not actual video downloads */}
        {isLoading && (
          <div className="mt-8">
            <DownloadResults isLoading={true} videos={[]} />
          </div>
        )}
      </div>
    </div>
  )
}
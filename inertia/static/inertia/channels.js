/**
 * A Django Channels transport for Inertia's live option.
 * @param {string | URL} endpoint
 * @returns {import('@inertiajs/core').LiveChannelTransport}
 */
export function djangoChannels(endpoint = '/ws/inertia/') {
  const subscriptions = new Map()
  const statusListeners = new Set()
  let socket
  let retry
  let delay = 500
  let connected = false

  function setStatus(status) {
    if (connected === status) return
    connected = status
    for (const listener of statusListeners) listener(status)
  }

  function send(action, { name, type }) {
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ action, name, type }))
    }
  }

  function reconnect() {
    if (!subscriptions.size) return
    retry = setTimeout(() => {
      retry = undefined
      connect()
    }, delay)
    delay = Math.min(delay * 2, 10000)
  }

  function connect() {
    if (socket || retry !== undefined) return
    let connection
    try {
      const url = new URL(endpoint, window.location.href)
      if (url.protocol === 'http:') url.protocol = 'ws:'
      if (url.protocol === 'https:') url.protocol = 'wss:'
      connection = new WebSocket(url)
    } catch {
      reconnect()
      return
    }
    socket = connection
    connection.onopen = () => {
      if (socket !== connection) return
      delay = 500
      for (const { channel } of subscriptions.values()) send('subscribe', channel)
      connection.send(JSON.stringify({ action: 'sync' }))
    }
    connection.onmessage = ({ data }) => {
      if (socket !== connection) return
      let message
      try {
        message = JSON.parse(data)
      } catch {
        return
      }
      if (message?.ready === true) {
        setStatus(true)
        return
      }
      if (!message || typeof message.name !== 'string' || typeof message.type !== 'string') return
      subscriptions.get(JSON.stringify([message.type, message.name]))?.handler(message.payload)
    }
    connection.onclose = () => {
      if (socket !== connection) return
      socket = undefined
      setStatus(false)
      reconnect()
    }
  }

  return {
    subscribeToChannel(channel, handler) {
      const key = JSON.stringify([channel.type, channel.name])
      subscriptions.set(key, { channel, handler })
      if (socket) send('subscribe', channel)
      else connect()

      return () => {
        subscriptions.delete(key)
        send('unsubscribe', channel)
        if (subscriptions.size) return
        clearTimeout(retry)
        retry = undefined
        const connection = socket
        socket = undefined
        connection?.close()
        setStatus(false)
      }
    },
    onStatusChange(listener) {
      statusListeners.add(listener)
      listener(connected)
      return () => statusListeners.delete(listener)
    },
  }
}

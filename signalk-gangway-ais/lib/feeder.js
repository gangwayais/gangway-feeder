'use strict'

// Gangway AIS feeder core. It keeps a short buffer of AIS sentences and posts them,
// gzipped, to the Gangway AIS intake with the station key. No runtime dependencies.

const zlib = require('zlib')
const { promisify } = require('util')
const gzip = promisify(zlib.gzip)

const KEY_RE = /^gw[0-9a-f]{32}$/
const AIS_RE = /^(\\[^\\]{1,200}\\)?[!$][A-Z]{2}VD[MO],[^\r\n]{5,200}$/
const OWN_RE = /^(\\[^\\]{1,200}\\)?[!$][A-Z]{2}VDO,/
const HOST_RE = /^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$/i
const LOOPBACK = new Set(['localhost', '127.0.0.1', '[::1]'])

const DEFAULT_HOST = 'ais.gangway.app'
const INGEST_PATH = '/api/ingest'
const MAX_LINES_PER_BATCH = 20000
const MAX_BUFFER = 100000
const MAX_AGE_MS = 120 * 1000
const AUTH_PAUSE_MS = 5 * 60 * 1000
const MAX_REDIRECTS = 3
const REQUEST_TIMEOUT_MS = 20 * 1000

const FEED_US = 'gangwayais.com/stations/feed-us/'
const MSG_NEED_KEY = `Enter your station key to start. Get it on ${FEED_US}`
const MSG_BAD_KEY = `Gangway AIS did not recognise this key. Check it on ${FEED_US}`

function validKey (key) {
  return typeof key === 'string' && KEY_RE.test(key.trim())
}

function isIpLiteral (host) {
  return /^\d{1,3}(\.\d{1,3}){3}$/.test(host) || host.includes(':') || host.startsWith('[')
}

// The intake address: a hostname (never an IP), or a full URL for local tests.
function resolveIntake (hostSetting) {
  const raw = String(hostSetting || '').trim() || DEFAULT_HOST
  if (/^https?:\/\//i.test(raw)) {
    let u
    try { u = new URL(raw) } catch (e) { return { error: 'The intake address is not a valid URL.' } }
    const h = u.hostname.toLowerCase()
    const loop = LOOPBACK.has(h) || LOOPBACK.has(`[${h}]`) || h === '::1'
    if (u.protocol === 'http:' && !loop) return { error: 'The intake address must use https.' }
    if (isIpLiteral(h) && !loop) return { error: 'Enter a hostname for the intake, not an IP address.' }
    if (u.pathname === '/' || u.pathname === '') u.pathname = INGEST_PATH
    return { url: u.toString() }
  }
  const host = raw.replace(/\/+$/, '').toLowerCase()
  if (isIpLiteral(host)) return { error: 'Enter a hostname for the intake, not an IP address.' }
  if (!HOST_RE.test(host)) return { error: 'The intake host is not a valid hostname.' }
  return { url: `https://${host}${INGEST_PATH}` }
}

function fmt (n) {
  return Number(n).toLocaleString('en-GB')
}

class Feeder {
  constructor (app, options, hooks = {}) {
    this.app = app
    this.key = String(options.key || '').trim()
    this.includeOwn = options.includeOwn === true
    this.includeOut = options.includeOut === true
    const sec = Math.min(120, Math.max(10, Number(options.interval) || 30))
    const t = options._test || {}
    this.intervalMs = Number(t.intervalMs) > 0 ? Number(t.intervalMs) : sec * 1000
    this.maxAgeMs = Number(t.maxAgeMs) > 0 ? Number(t.maxAgeMs) : MAX_AGE_MS
    this.pauseMs = Number(t.pauseMs) > 0 ? Number(t.pauseMs) : AUTH_PAUSE_MS
    this.now = hooks.now || Date.now
    this.fetch = hooks.fetch || globalThis.fetch
    this.intakeSetting = options.advanced && options.advanced.host
    this.buffer = []
    this.timer = null
    this.listeners = []
    this.inFlight = false
    this.pausedUntil = 0
    this.movedTo = null
    this.hourBuckets = new Map()
    this.lastReply = null
    this.seen = 0
    this.dropped = 0
    this.stopped = false
  }

  // Returns false (and shows why) when the feeder must not run.
  start () {
    if (!validKey(this.key)) {
      this.app.setPluginError(MSG_NEED_KEY)
      return false
    }
    const intake = resolveIntake(this.intakeSetting)
    if (intake.error) {
      this.app.setPluginError(intake.error)
      return false
    }
    this.url = intake.url
    this.listen('nmea0183')
    if (this.includeOut) this.listen('nmea0183out')
    this.timer = setInterval(() => { this.flush().catch(() => {}) }, this.intervalMs)
    this.app.setPluginStatus(`Listening for AIS sentences. The first batch goes to Gangway AIS within ${Math.round(this.intervalMs / 1000)} s.`)
    this.app.debug(`feeding ${this.url} every ${this.intervalMs} ms, own vessel ${this.includeOwn}, out ${this.includeOut}`)
    return true
  }

  listen (event) {
    const fn = (data) => this.onSentence(data)
    this.app.on(event, fn)
    this.listeners.push([event, fn])
  }

  stop () {
    this.stopped = true
    if (this.timer) clearInterval(this.timer)
    this.timer = null
    const off = (this.app.removeListener || this.app.off || (() => {})).bind(this.app)
    for (const [event, fn] of this.listeners) off(event, fn)
    this.listeners = []
    this.buffer = []
  }

  onSentence (data) {
    if (this.stopped) return
    const text = typeof data === 'string' ? data : (data && typeof data.sentence === 'string' ? data.sentence : null)
    if (!text) return
    for (const part of text.split(/\r?\n/)) {
      const line = part.trim()
      if (!line || !AIS_RE.test(line)) continue
      if (!this.includeOwn && OWN_RE.test(line)) continue
      this.seen++
      this.buffer.push({ t: this.now(), line })
    }
    if (this.buffer.length > MAX_BUFFER) {
      const extra = this.buffer.length - MAX_BUFFER
      this.buffer.splice(0, extra)
      this.dropped += extra
    }
  }

  dropStale () {
    const cutoff = this.now() - this.maxAgeMs
    let i = 0
    while (i < this.buffer.length && this.buffer[i].t < cutoff) i++
    if (i) {
      this.buffer.splice(0, i)
      this.dropped += i
      this.app.debug(`dropped ${i} sentences older than ${this.maxAgeMs / 1000} s`)
    }
  }

  async flush () {
    if (this.stopped || this.inFlight) return
    this.dropStale()
    if (this.now() < this.pausedUntil) return
    if (!this.buffer.length) {
      this.showStatus()
      return
    }
    const batch = this.buffer.slice(0, MAX_LINES_PER_BATCH)
    this.inFlight = true
    try {
      const body = await gzip(Buffer.from(batch.map(b => b.line).join('\n') + '\n', 'utf8'))
      const res = await this.post(body)
      if (this.stopped) return
      if (res.status === 401 || res.status === 403) {
        this.pausedUntil = this.now() + this.pauseMs
        this.buffer = []
        this.lastReply = 'key not recognised'
        this.app.setPluginError(MSG_BAD_KEY)
        return
      }
      if (res.status < 200 || res.status >= 300) {
        this.lastReply = `HTTP ${res.status}`
        this.app.setPluginError(`Gangway AIS answered HTTP ${res.status}. Trying again in ${Math.round(this.intervalMs / 1000)} s.`)
        return
      }
      let reply = {}
      try { reply = JSON.parse(res.text || '{}') } catch (e) {}
      // Sent: take these lines out of the buffer (new ones may have arrived meanwhile).
      const sentUpTo = batch[batch.length - 1]
      const idx = this.buffer.indexOf(sentUpTo)
      if (idx >= 0) this.buffer.splice(0, idx + 1)
      this.addToHour(batch.length)
      this.lastReply = reply.ok === false ? 'not ok' : 'ok'
      this.app.debug(`sent ${batch.length}, reply ${res.text}`)
      this.showStatus()
    } catch (err) {
      if (this.stopped) return
      this.lastReply = 'no answer'
      this.app.setPluginError(`Could not reach Gangway AIS (${err && err.message ? err.message : err}). Trying again in ${Math.round(this.intervalMs / 1000)} s.`)
    } finally {
      this.inFlight = false
    }
  }

  // POST with manual redirects, so the key goes only where we choose (https, or the test loopback).
  async post (body) {
    let url = this.movedTo || this.url
    for (let hop = 0; hop <= MAX_REDIRECTS; hop++) {
      const ctrl = new AbortController()
      const tm = setTimeout(() => ctrl.abort(), REQUEST_TIMEOUT_MS)
      let res
      try {
        res = await this.fetch(url, {
          method: 'POST',
          redirect: 'manual',
          signal: ctrl.signal,
          headers: {
            Authorization: `Bearer ${this.key}`,
            'Content-Type': 'text/plain; charset=utf-8',
            'Content-Encoding': 'gzip',
            'User-Agent': 'signalk-gangway-ais'
          },
          body
        })
      } finally {
        clearTimeout(tm)
      }
      if ((res.status === 307 || res.status === 308) && res.headers.get('location')) {
        const next = new URL(res.headers.get('location'), url)
        const from = new URL(url)
        const sameOrigin = next.origin === from.origin
        if (next.protocol !== 'https:' && !sameOrigin) throw new Error('intake moved to an address that is not https')
        if (res.body && res.body.cancel) await res.body.cancel().catch(() => {})
        url = next.toString()
        if (res.status === 308) this.movedTo = url
        this.app.debug(`intake moved (${res.status}) to ${url}`)
        continue
      }
      const text = await res.text().catch(() => '')
      return { status: res.status, text }
    }
    throw new Error('too many redirects')
  }

  addToHour (n) {
    const minute = Math.floor(this.now() / 60000)
    this.hourBuckets.set(minute, (this.hourBuckets.get(minute) || 0) + n)
    for (const m of this.hourBuckets.keys()) if (m <= minute - 60) this.hourBuckets.delete(m)
  }

  sentLastHour () {
    const minute = Math.floor(this.now() / 60000)
    let sum = 0
    for (const [m, n] of this.hourBuckets) if (m > minute - 60) sum += n
    return sum
  }

  showStatus () {
    const n = this.sentLastHour()
    if (!this.lastReply) {
      this.app.setPluginStatus('Listening for AIS sentences. Nothing received yet from your NMEA 0183 connections.')
      return
    }
    const word = n === 1 ? 'sentence' : 'sentences'
    this.app.setPluginStatus(`Sending to Gangway AIS: ${fmt(n)} ${word} in the last hour, last reply ${this.lastReply}`)
  }
}

module.exports = { Feeder, validKey, resolveIntake, MSG_NEED_KEY, MSG_BAD_KEY, AIS_RE, DEFAULT_HOST }

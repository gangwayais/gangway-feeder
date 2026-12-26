'use strict'

// Tests against the local stand-in intake (tests/fake_intake.py). Nothing here talks to the real server.

const test = require('node:test')
const assert = require('node:assert/strict')
const { spawn } = require('node:child_process')
const path = require('node:path')
const net = require('node:net')
const EventEmitter = require('node:events')
const zlib = require('node:zlib')

const makePluginRaw = require('..')
const live = []
const makePlugin = (app) => { const p = makePluginRaw(app); live.push(p); return p }
test.after(() => { for (const p of live) p.stop() })
const { Feeder, MSG_NEED_KEY, MSG_BAD_KEY, resolveIntake, validKey } = require('../lib/feeder')

const FAKE = process.env.FAKE_INTAKE || path.resolve(__dirname, '../../tests/fake_intake.py')
const KEY = 'gw' + '0123456789abcdef'.repeat(2)
const OTHER_KEY = 'gw' + 'fedcba9876543210'.repeat(2)

const VDM1 = '!AIVDM,1,1,,A,13u?etPv2;0n:dDPwUM1U1Cb069D,0*23'
const VDM2 = '!AIVDM,1,1,,B,15M67FC000G?ufbE`FepT@3n00Sa,0*5C'
const VDO = '!AIVDO,1,1,,,B5NJ;PP005l4ot5Isbl03wsUkP06,0*76'
const JUNK = ['$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47', 'hello', '!AIVDM,abc', '']

const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms))

function freePort () {
  return new Promise((resolve, reject) => {
    const s = net.createServer()
    s.unref()
    s.on('error', reject)
    s.listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => resolve(p)) })
  })
}

async function startIntake ({ redirect = false } = {}) {
  const http = await freePort()
  const udp = await freePort()
  const args = [FAKE, '--http', String(http), '--udp', String(udp), '--key', KEY]
  if (redirect) args.push('--redirect')
  const proc = spawn('python3', args, { stdio: ['ignore', 'pipe', 'pipe'] })
  await new Promise((resolve, reject) => {
    const t = setTimeout(() => reject(new Error('fake intake did not start')), 5000)
    proc.stdout.on('data', d => { if (String(d).includes('fake intake')) { clearTimeout(t); resolve() } })
    proc.on('exit', c => reject(new Error('fake intake exited ' + c)))
  })
  const base = `http://127.0.0.1:${http}`
  return {
    url: `${base}/api/ingest`,
    stats: async () => (await fetch(`${base}/stats`)).json(),
    stop: () => new Promise(resolve => { proc.once('exit', resolve); proc.kill('SIGTERM') })
  }
}

function fakeApp () {
  const app = new EventEmitter()
  app.statuses = []
  app.errors = []
  app.setPluginStatus = (m) => app.statuses.push(m)
  app.setPluginError = (m) => app.errors.push(m)
  app.debug = () => {}
  app.signalk = new EventEmitter()
  return app
}

function emitAll (app, lines, event = 'nmea0183') {
  for (const l of lines) app.emit(event, l)
}

const TEST = { intervalMs: 150 }

test('no key, or a key of the wrong form: nothing is sent and the owner is asked for the key', async () => {
  const intake = await startIntake()
  try {
    const bad = [undefined, '', '   ', 'gw123', 'GW0123456789ABCDEF0123456789ABCDEF', 'gw0123456789abcdef0123456789abcdeg',
      'gw0123456789abcdef0123456789abcdef0', 'anonymous', null]
    for (const key of bad) {
      const app = fakeApp()
      const plugin = makePlugin(app)
      plugin.start({ key, advanced: { host: intake.url }, _test: TEST })
      assert.equal(plugin._feeder, null, `no feeder for key ${key}`)
      assert.equal(app.listenerCount('nmea0183'), 0)
      assert.equal(app.listenerCount('nmea0183out'), 0)
      assert.deepEqual(app.errors, [MSG_NEED_KEY])
      for (let i = 0; i < 4; i++) { emitAll(app, [VDM1, VDM2, VDO]); await sleep(150) }
      plugin.stop()
    }
    // start() with no options at all
    const app = fakeApp()
    const plugin = makePlugin(app)
    plugin.start(undefined)
    assert.deepEqual(app.errors, [MSG_NEED_KEY])
    emitAll(app, [VDM1])
    await sleep(300)
    const s = await intake.stats()
    assert.equal(s.posts, 0)
    assert.equal(s.http_batches, 0)
    assert.equal(s.udp_lines, 0)
    assert.equal(s.refused, 0)
  } finally { await intake.stop() }
})

test('valid key: gzip, bearer key, VDM sent, own vessel held back by default, junk dropped', async () => {
  const intake = await startIntake()
  try {
    const app = fakeApp()
    const plugin = makePlugin(app)
    plugin.start({ key: KEY, advanced: { host: intake.url }, _test: TEST })
    assert.ok(plugin._feeder)
    assert.equal(app.errors.length, 0)
    emitAll(app, [VDM1, VDM2, VDO, ...JUNK])
    emitAll(app, [VDM2], 'nmea0183out') // not forwarded unless ticked
    app.signalk.emit('nmea0183', VDM1) // the other emitter is not listened to (would double count)
    await sleep(500)
    const s = await intake.stats()
    assert.equal(s.http_accepted, 2)
    assert.equal(s.http_ignored, 0)
    assert.equal(s.gzip, s.http_batches)
    assert.ok(s.auth.length >= 1 && s.auth.every(a => a === 'bearer'))
    assert.ok(!s.last.some(l => l.includes('VDO')))
    assert.match(app.statuses.at(-1), /^Sending to Gangway AIS: 2 sentences in the last hour, last reply ok$/)
    plugin.stop()
  } finally { await intake.stop() }
})

test('own vessel and nmea0183out are sent only when ticked; tag blocks kept', async () => {
  const intake = await startIntake()
  try {
    const app = fakeApp()
    const plugin = makePlugin(app)
    plugin.start({ key: '  ' + KEY + ' ', includeOwn: true, includeOut: true, advanced: { host: intake.url }, _test: TEST })
    const tagged = '\\s:boat,c:1766600000*00\\' + VDM1
    emitAll(app, [VDM1, VDO, tagged])
    emitAll(app, [VDM2 + '\r\n'], 'nmea0183out')
    await sleep(500)
    const s = await intake.stats()
    assert.equal(s.http_accepted, 4)
    assert.ok(s.last.includes(VDO))
    assert.ok(s.last.includes(tagged))
    plugin.stop()
  } finally { await intake.stop() }
})

test('wrong key: error shown, sending pauses, listening goes on', async () => {
  const intake = await startIntake()
  try {
    const app = fakeApp()
    const plugin = makePlugin(app)
    plugin.start({ key: OTHER_KEY, advanced: { host: intake.url }, _test: { intervalMs: 150, pauseMs: 60000 } })
    emitAll(app, [VDM1])
    await sleep(400)
    assert.equal(app.errors.at(-1), MSG_BAD_KEY)
    for (let i = 0; i < 4; i++) { emitAll(app, [VDM1, VDM2]); await sleep(150) }
    const s = await intake.stats()
    assert.equal(s.refused, 1, 'only one try during the pause')
    assert.equal(s.http_accepted, 0)
    assert.equal(app.listenerCount('nmea0183'), 1, 'still listening')
    assert.ok(plugin._feeder.buffer.length > 0, 'still collecting')
    plugin.stop()
  } finally { await intake.stop() }
})

test('wrong key: after the pause it tries again', async () => {
  const intake = await startIntake()
  try {
    const app = fakeApp()
    const plugin = makePlugin(app)
    plugin.start({ key: OTHER_KEY, advanced: { host: intake.url }, _test: { intervalMs: 100, pauseMs: 400 } })
    for (let i = 0; i < 10; i++) { emitAll(app, [VDM1]); await sleep(100) }
    const s = await intake.stats()
    assert.ok(s.refused >= 2 && s.refused <= 4, `refused ${s.refused}`)
    plugin.stop()
  } finally { await intake.stop() }
})

test('308 redirect: the batch follows the moved door with the key and body, later batches go straight there', async () => {
  const intake = await startIntake({ redirect: true })
  try {
    const app = fakeApp()
    const plugin = makePlugin(app)
    plugin.start({ key: KEY, advanced: { host: intake.url }, _test: TEST })
    emitAll(app, [VDM1, VDM2])
    await sleep(400)
    let s = await intake.stats()
    assert.equal(s.redirected, 1)
    assert.equal(s.http_accepted, 2)
    assert.equal(s.refused, 0)
    assert.match(plugin._feeder.movedTo, /\/api\/ingest2$/)
    emitAll(app, [VDM1])
    await sleep(400)
    s = await intake.stats()
    assert.equal(s.http_accepted, 3)
    assert.equal(s.posts, 3, '308, then two posts to the new door')
    plugin.stop()
  } finally { await intake.stop() }
})

test('stop() clears the timer and every listener; nothing goes out afterwards', async () => {
  const intake = await startIntake()
  try {
    const app = fakeApp()
    const plugin = makePlugin(app)
    plugin.start({ key: KEY, includeOut: true, advanced: { host: intake.url }, _test: TEST })
    const f = plugin._feeder
    assert.equal(app.listenerCount('nmea0183'), 1)
    assert.equal(app.listenerCount('nmea0183out'), 1)
    emitAll(app, [VDM1])
    plugin.stop()
    assert.equal(f.timer, null)
    assert.equal(app.listenerCount('nmea0183'), 0)
    assert.equal(app.listenerCount('nmea0183out'), 0)
    assert.equal(plugin._feeder, null)
    emitAll(app, [VDM1, VDM2])
    await sleep(500)
    const s = await intake.stats()
    assert.equal(s.posts, 0)
    // starting twice does not stack listeners
    plugin.start({ key: KEY, advanced: { host: intake.url }, _test: TEST })
    plugin.start({ key: KEY, advanced: { host: intake.url }, _test: TEST })
    assert.equal(app.listenerCount('nmea0183'), 1)
    plugin.stop()
    assert.equal(app.listenerCount('nmea0183'), 0)
  } finally { await intake.stop() }
})

test('retry buffer: unsent lines are kept and resent, but dropped once older than 120 s', async () => {
  let now = 1_000_000
  const calls = []
  let fail = true
  const fakeFetch = async (url, init) => {
    calls.push(zlib.gunzipSync(init.body).toString().trim().split('\n'))
    if (fail) throw new Error('offline')
    return { status: 200, headers: new Map(), text: async () => '{"ok":true,"accepted":1}' }
  }
  const app = fakeApp()
  const f = new Feeder(app, { key: KEY, _test: { intervalMs: 3600000 } }, { now: () => now, fetch: fakeFetch })
  assert.equal(f.start(), true)
  try {
    emitAll(app, [VDM1])
    await f.flush() // offline: kept
    assert.equal(f.buffer.length, 1)
    assert.match(app.errors.at(-1), /Could not reach Gangway AIS/)
    now += 60_000
    emitAll(app, [VDM2])
    fail = false
    await f.flush() // back online within 120 s: both go
    assert.deepEqual(calls.at(-1), [VDM1, VDM2])
    assert.equal(f.buffer.length, 0)

    fail = true
    emitAll(app, [VDM1])
    await f.flush()
    now += 121_000 // too old now
    emitAll(app, [VDM2])
    fail = false
    const before = calls.length
    await f.flush()
    assert.equal(calls.length, before + 1)
    assert.deepEqual(calls.at(-1), [VDM2], 'the stale line was dropped')

    now += 121_000 // only stale lines left: no post at all
    emitAll(app, [])
    f.buffer.push({ t: now - 130_000, line: VDM1 })
    const n = calls.length
    await f.flush()
    assert.equal(calls.length, n)
  } finally { f.stop() }
})

test('at most 20000 lines per batch', async () => {
  const sizes = []
  const fakeFetch = async (url, init) => {
    sizes.push(zlib.gunzipSync(init.body).toString().trim().split('\n').length)
    return { status: 200, headers: new Map(), text: async () => '{"ok":true}' }
  }
  const app = fakeApp()
  const f = new Feeder(app, { key: KEY, _test: { intervalMs: 3600000 } }, { fetch: fakeFetch })
  f.start()
  try {
    for (let i = 0; i < 25000; i++) app.emit('nmea0183', VDM1)
    await f.flush()
    await f.flush()
    assert.deepEqual(sizes, [20000, 5000])
  } finally { f.stop() }
})

test('intake address rules: hostname only, https, full URL for local tests', () => {
  assert.equal(resolveIntake('').url, 'https://ais.gangway.app/api/ingest')
  assert.equal(resolveIntake(undefined).url, 'https://ais.gangway.app/api/ingest')
  assert.equal(resolveIntake('Ingest.Example.org').url, 'https://ingest.example.org/api/ingest')
  assert.ok(resolveIntake('192.0.2.10').error)
  assert.ok(resolveIntake('https://192.0.2.10/api/ingest').error)
  assert.ok(resolveIntake('http://example.org/api/ingest').error)
  assert.ok(resolveIntake('not a host').error)
  assert.equal(resolveIntake('http://127.0.0.1:18080/api/ingest').url, 'http://127.0.0.1:18080/api/ingest')
  assert.equal(validKey(KEY), true)
  assert.equal(validKey('gw' + 'a'.repeat(31)), false)
})

test('settings page: title, fields and password widget', () => {
  const p = makePlugin(fakeApp())
  assert.equal(p.id, 'signalk-gangway-ais')
  assert.equal(p.name, 'Gangway AIS feeder')
  assert.equal(p.schema.title, 'Gangway AIS feeder')
  assert.deepEqual(Object.keys(p.schema.properties), ['key', 'interval', 'includeOwn', 'includeOut', 'advanced'])
  assert.equal(p.uiSchema.key['ui:widget'], 'password')
  assert.equal(p.schema.properties.includeOwn.default, false)
  assert.equal(p.schema.properties.key.default, '')
  const text = JSON.stringify(p.schema) + p.description
  assert.ok(!/\bship\b/i.test(text))
})

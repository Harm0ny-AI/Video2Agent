// Minimal DSH service registration for the real plugin routes and tool.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import http from 'node:http'
import path from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { createCampaignManager } from '../packages/dsh-video2agent/campaign.js'
import { apply, __test } from '../packages/dsh-video2agent/index.js'

const [long, captioned, uncaptioned] = process.argv.slice(2)
const routes = new Map()
let tool
const server = http.createServer((req, res) => {
  const handler = routes.get(req.url.split('?')[0])
  if (handler) handler(req, res)
  else res.writeHead(404).end()
})
await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
const origin = 'http://127.0.0.1:' + server.address().port
apply({
  logger: { info() {} },
  commands: { register() {} },
  get(name) {
    if (name === 'tools') return { register(value) { tool = value } }
    if (name === 'webServer') return { register(route) { routes.set(route.path, route.handler) }, getOrigin: () => origin }
  },
})

async function execute(args) {
  const out = await tool.execute(args)
  assert.equal(out.ok, true, out.text)
  return JSON.parse(out.text)
}
const start = (source, force = false) => execute({ command: 'ingest', source, force })
const wait = (id) => execute({ command: 'ingest', job_id: id, wait_ms: 45000 })
async function status(id) {
  const res = await fetch(origin + '/api/video2agent/job?id=' + id + '&overview=0')
  assert.ok(res.ok, await res.clone().text())
  return (await res.json()).job
}
async function until(read, accept, timeout = 30000) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const value = await read()
    if (accept(value)) return value
    await delay(40)
  }
  assert.fail('Timed out waiting for DSH progress')
}
async function cancel(id, expectedStatus = 200) {
  const res = await fetch(origin + '/api/video2agent/jobs/cancel', {
    method: 'POST',
    headers: { Origin: origin, 'Content-Type': 'application/json' },
    body: JSON.stringify({ job_id: id }),
  })
  assert.equal(res.status, expectedStatus, await res.text())
}

const home = process.env.VIDEO2AGENT_HOME
const campaign = createCampaignManager({
  home: () => home,
  startShortlistJobs: __test.startShortlistJobs,
  readJobSidecar(id) {
    try { return JSON.parse(fs.readFileSync(path.join(home, 'jobs', id + '.json'), 'utf8')).job }
    catch { return null }
  },
  readJob: status,
})
const transcript = (job) => job.overview?.capabilities?.transcript

try {
  const batch = await campaign.start([
    { video_id: 'speech', url: long, title: 'Speech' },
    { video_id: 'duplicate', url: long, title: 'Same video' },
  ], 'subprocess', 2)
  const [main, duplicate] = batch.items.map((item) => item.job_id)
  assert.ok(main, JSON.stringify(batch))
  assert.equal(batch.items[0].state, 'queued')
  const ready = wait(main)
  await until(() => status(main), (row) => row.stage === 'transcribing' && row.progress >= 0.16)
  assert.equal((await campaign.refresh(batch.id)).items[0].state, 'running')
  const fast = await start(captioned)
  const queued = await until(() => status(duplicate), (row) => row.message === 'Waiting for this video.')
  assert.equal(queued.state, 'queued')
  await cancel(duplicate)
  assert.equal((await wait(duplicate)).state, 'canceled')
  assert.equal((await campaign.refresh(batch.id)).items[1].state, 'canceled')
  const captionJob = await wait(fast.job_id)
  assert.equal(captionJob.state, 'ready')
  assert.equal(transcript(captionJob), true)
  assert.equal(captionJob.setup_hint, undefined)
  assert.equal((await execute({ command: 'outline', detail: 'overview', video_id: captionJob.video_id }))
    .capabilities.transcript, true)
  assert.ok(__test.workerPid(), 'the read did not use DSH’s warm worker')
  fs.writeFileSync(path.join(home, 'caption-job-observed'), '')
  const completed = await ready
  assert.equal(completed.state, 'ready', JSON.stringify(completed))
  assert.equal(transcript(completed), true)
  assert.equal((await campaign.refresh(batch.id)).status, 'complete')
  await cancel(main, 409)
  assert.equal((await campaign.refresh(batch.id)).items[0].state, 'ready')

  // The test provider leaves requests open once this marker is written.
  fs.writeFileSync(path.join(home, 'stall-provider'), '')
  const stalled = await start(long, true)
  await until(() => Promise.resolve(fs.existsSync(path.join(home, 'provider-in-flight'))), Boolean)
  const before = Date.now()
  await cancel(stalled.job_id)
  assert.equal((await wait(stalled.job_id)).state, 'canceled')
  assert.ok(Date.now() - before < 5000, 'cancel waited for the speech provider')

  fs.writeFileSync(path.join(home, 'fail-provider'), '')
  const broken = await start(long, true)
  const failure = await tool.execute({ command: 'ingest', job_id: broken.job_id, wait_ms: 45000 })
  assert.equal(failure.ok, false, failure.text)
  assert.equal(JSON.parse(failure.text).job.state, 'failed', failure.text)
  assert.equal((await status(main)).state, 'ready', 'the failed rebuild replaced the prior ready job')

  delete process.env.VIDEO2AGENT_CLOUD_API_KEY
  __test.stopWorker()
  const fresh = path.join(path.dirname(home), 'first-run')
  fs.mkdirSync(path.join(fresh, 'tools'), { recursive: true })
  fs.copyFileSync(path.join(home, 'tools', 'ffmpeg.json'), path.join(fresh, 'tools', 'ffmpeg.json'))
  process.env.VIDEO2AGENT_HOME = fresh
  const firstRun = await wait((await start(uncaptioned)).job_id)
  assert.equal(firstRun.state, 'ready')
  assert.equal(firstRun.overview.capabilities.transcript, false)
  assert.equal(firstRun.overview.capabilities.visual_on_demand, true)
  assert.ok(firstRun.setup_hint)
} finally {
  __test.stopWorker()
  server.closeAllConnections()
  server.close()
}

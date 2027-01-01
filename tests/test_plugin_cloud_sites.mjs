// Render settings before the first refresh, including a cached pre-upgrade response.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'

const bundle = fs.readFileSync(new URL('../packages/dsh-video2agent/client.js', import.meta.url), 'utf8')

function renderCloud(provider) {
  const saved = JSON.stringify({
    cloud: { state: 'ready', invite_url: 'https://example.invalid/expired' },
    cloudDraft: { provider },
  })
  let loaded, settings
  const React = {
    createElement: (type, props, ...children) => ({ type, props: props || {}, children }),
    useState: init => [typeof init === 'function' ? init() : init, () => {}],
    useEffect() {},
    useRef: current => ({ current }),
  }
  vm.runInNewContext(bundle, {
    window: { __ModuleLoader__: { load: mod => { loaded = mod } } },
    localStorage: { getItem: key => key === 'video2agent.settings.cache.v1' ? saved : null },
    document: { createElement: () => ({ setAttribute() {} }), head: { appendChild() {} } },
    setTimeout() {}, clearTimeout() {}, URL, console,
  })
  const slots = {
    inject: (_, fn) => fn(),
    register(spec, component) {
      if (spec.name === 'settings.section' && spec.id === 'video2agent') settings = component
      return () => {}
    },
  }
  loaded.factory(() => React).apply({ get: name => name === 'slots' ? slots : undefined, effect() {} })
  const tree = settings({})
  const links = []
  JSON.stringify(tree, (_, node) => {
    if (node?.type === 'a' && node.props['data-vp-site']) links.push(node.props.href)
    return node
  })
  assert.doesNotMatch(JSON.stringify(tree), /example\.invalid|赠金|邀请注册|邀请码|免费额度|默认模型免费/)
  return links
}

assert.deepEqual(renderCloud('siliconflow'), ['https://cloud.siliconflow.cn', 'https://www.siliconflow.com'])
assert.deepEqual(renderCloud('custom'), [])
console.log('Cloud links OK, including cached settings and custom providers')

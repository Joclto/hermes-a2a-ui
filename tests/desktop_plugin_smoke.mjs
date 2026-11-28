// Registration + render smoke harness for desktop/plugin.js (hermes-a2a-ui).
// Runs the disk plugin uncompiled in a vm arena with stub SDK/React modules —
// the same approach as the hermes-memory-ui smoke test. Prints a JSON summary
// on success (the pytest wrapper asserts on it).
//
// Usage: node --experimental-vm-modules desktop_plugin_smoke.mjs <plugin.js path>

import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import process from 'node:process'
import vm from 'node:vm'

const pluginPath = process.argv[2]
if (!pluginPath) throw new Error('desktop plugin path is required')

const source = await fs.readFile(pluginPath, 'utf8')

// --- fixtures ------------------------------------------------------------------

let activeLocale = 'en'
let viewportValue = { width: 1400, height: 900, narrow: false }
let queryMode = 'loading' // 'loading' | 'ready' | 'down'
let stateCursor = 0
const stateValues = new Map()
const navigations = []
const notifications = []
const invalidations = []
const eventSubs = []
const localeListeners = []
const restCalls = []
const mutationCalls = []
let bundlesRef = null

const FIXTURES = {
  status: {
    available: true,
    platform_enabled: true,
    plugin_version: '0.1.0',
    adapter_connected: true,
    port: 9900,
    bind_scope: 'loopback',
    token_configured: true,
    task_store: { available: true, total_seen: 3, active: 1, terminal: 2, max_terminal_kept: 100 },
    metrics: { inbound_total: 4, outbound_total: 5 },
    console: { exchanges_in_memory: 1, traffic_records: 2 }
  },
  peers: {
    available: true,
    count: 2,
    peers: [
      { name: 'alpha', url: 'peer-alpha-label', auth_type: 'bearer', auth_configured: true, timeout: 5, capabilities: ['research'] },
      { name: 'beta', url: 'peer-beta-label', auth_type: null, auth_configured: false, timeout: 4, capabilities: [] }
    ],
    probes: [
      { name: 'alpha', url: 'peer-alpha-label', reachable: true, latency_ms: 12.5, protocol: '1.0', agent_name: '<script>alert(1)</script>', findings: [] },
      { name: 'beta', url: 'peer-beta-label', reachable: false, error: { kind: 'timeout', message: 'request timed out' } }
    ]
  },
  conversations: {
    available: true,
    count: 1,
    conversations: [
      { context_id: 'ctx-abc', message_count: 2, first_ts: 1_700_000_000, last_ts: 1_700_000_500, direction: 'inbound', peer: 'peer-alpha-label', origin: null }
    ]
  },
  thread: {
    available: true,
    context_id: 'ctx-abc',
    count: 1,
    messages: [
      { ts: 1_700_000_000, role: 'ROLE_USER', text: '<img src=x onerror=alert(1)>', task_id: 'task-1' }
    ]
  }
}

function statusDownFixture() {
  return { available: false, reason: 'built-in A2A platform plugin is not importable' }
}

function fixtureFor(queryKey) {
  const kind = queryKey[1]
  if (kind === 'status') return queryMode === 'down' ? statusDownFixture() : FIXTURES.status
  if (kind === 'peers') return FIXTURES.peers
  if (kind === 'conversations') return FIXTURES.conversations
  if (kind === 'conversation') return FIXTURES.thread
  return undefined
}

// --- stub SDK -------------------------------------------------------------------

function pluginT(key, ...args) {
  const bundle = (bundlesRef && bundlesRef[activeLocale]) || (bundlesRef && bundlesRef.en) || {}
  const value = bundle[key]
  if (value === undefined) throw new Error(`missing i18n key: ${key} (${activeLocale})`)
  return typeof value === 'function' ? value(...args) : value
}

const sdkValues = {
  Badge: function Badge() {},
  Button: function Button() {},
  CopyButton: function CopyButton() {},
  Dialog: function Dialog() {},
  DialogContent: function DialogContent() {},
  DialogDescription: function DialogDescription() {},
  DialogHeader: function DialogHeader() {},
  DialogTitle: function DialogTitle() {},
  EmptyState: function EmptyState() {},
  ErrorState: function ErrorState() {},
  Input: function Input() {},
  PALETTE_AREA: 'palette.commands',
  ROUTES_AREA: 'routes',
  ScrollArea: function ScrollArea() {},
  Select: function Select() {},
  SelectContent: function SelectContent() {},
  SelectItem: function SelectItem() {},
  SelectTrigger: function SelectTrigger() {},
  SelectValue: function SelectValue() {},
  Separator: function Separator() {},
  SIDEBAR_NAV_AREA: 'sidebar.nav',
  Skeleton: function Skeleton() {},
  StatusDot: function StatusDot() {},
  Tabs: function Tabs() {},
  TabsList: function TabsList() {},
  TabsTrigger: function TabsTrigger() {},
  Textarea: function Textarea() {},
  cn: (...values) => values.filter(Boolean).join(' '),
  fmtDateTime: new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeStyle: 'short' }),
  host: {
    state: {
      viewport: { get: () => viewportValue }
    },
    navigate: path => navigations.push(path),
    notify: input => notifications.push(input),
    notifyError: (error, fallback) => notifications.push({ error: String(error), fallback })
  },
  isSubmitEnter: event => Boolean(event && event.key === 'Enter' && !event.shiftKey && !event.isComposing),
  queryClient: {
    invalidateQueries: input => invalidations.push(input)
  },
  useMutation: () => ({
    mutate: input => mutationCalls.push(input),
    isPending: false,
    error: null,
    data: undefined
  }),
  usePluginI18n: () => pluginT,
  useQuery: options => {
    if (queryMode === 'loading') return { data: undefined, isLoading: true, error: null, refetch: () => {} }
    if (queryMode === 'down') {
      if (options.queryKey[1] === 'status') {
        return { data: undefined, isLoading: false, error: new Error('plugin routes missing'), refetch: () => {} }
      }
      return { data: undefined, isLoading: false, error: null, refetch: () => {} }
    }
    const data = fixtureFor(options.queryKey)
    return { data, isLoading: false, error: null, refetch: () => {} }
  },
  useValue: atom => atom.get()
}

const reactValues = {
  useEffect: () => {},
  useMemo: fn => fn(),
  useState: initial => {
    const index = stateCursor++
    if (stateValues.has(index)) return [stateValues.get(index), value => { stateValues.set(index, value) }]
    return [initial, () => {}]
  }
}

const runtimeValues = {
  Fragment: Symbol.for('react.fragment'),
  jsx: (type, props) => ({ type, props: props ?? {} }),
  jsxs: (type, props) => ({ type, props: props ?? {} })
}

const context = vm.createContext({
  URL,
  URLSearchParams,
  Intl,
  Date,
  Number,
  String,
  Boolean,
  Array,
  Object,
  JSON,
  Math,
  Symbol,
  encodeURIComponent,
  clearTimeout,
  setTimeout,
  console,
  Promise
})

function synthetic(identifier, values) {
  const names = Object.keys(values)
  return new vm.SyntheticModule(
    names,
    function initialize() {
      for (const name of names) this.setExport(name, values[name])
    },
    { context, identifier }
  )
}

const dependencies = {
  '@hermes/plugin-sdk': synthetic('@hermes/plugin-sdk', sdkValues),
  react: synthetic('react', reactValues),
  'react/jsx-runtime': synthetic('react/jsx-runtime', runtimeValues)
}

const module = new vm.SourceTextModule(source, { context, identifier: pluginPath })
await module.link(async specifier => {
  const dependency = dependencies[specifier]
  if (!dependency) throw new Error(`unsupported import: ${specifier}`)
  return dependency
})
await module.evaluate()

const plugin = module.namespace.default
if (!plugin || typeof plugin.register !== 'function') {
  throw new Error('desktop plugin must default-export a registerable plugin')
}

// --- registration smoke -----------------------------------------------------------

const contributions = []
const ctx = {
  i18n: {
    register: bundles => {
      bundlesRef = bundles
      return () => {}
    },
    t: key => pluginT(key),
    onLocaleChange: listener => {
      localeListeners.push(listener)
      return () => {}
    }
  },
  register: contribution => {
    contributions.push(contribution)
    return () => {}
  },
  registerMany: values => {
    contributions.push(...values)
    return () => {}
  },
  rest: async (path, options = {}) => {
    restCalls.push({ path, options })
    return {}
  },
  onEvent: (type, listener) => {
    eventSubs.push({ type })
    return () => {}
  },
  onDispose: () => {},
  storage: {
    get: (_key, fallback) => fallback,
    remove: () => {},
    set: () => {}
  }
}

plugin.register(ctx)
assert.equal(plugin.id, 'hermes-a2a-ui')
assert.equal(contributions.filter(item => item.area === sdkValues.ROUTES_AREA).length, 1)
assert.equal(contributions.filter(item => item.area === sdkValues.SIDEBAR_NAV_AREA).length, 1)
assert.equal(contributions.filter(item => item.area === sdkValues.PALETTE_AREA).length, 1)

const route = contributions.find(item => item.area === sdkValues.ROUTES_AREA)
const navEn = contributions.find(item => item.area === sdkValues.SIDEBAR_NAV_AREA)
const paletteEn = contributions.find(item => item.area === sdkValues.PALETTE_AREA)
assert.equal(route.data.path, '/a2a')
assert.equal(typeof route.render, 'function')
assert.equal(navEn.data.path, '/a2a')
assert.equal(navEn.data.label, 'A2A')
assert.equal(navEn.data.codicon, 'comment-discussion')
assert.equal(paletteEn.data.id, 'hermes-a2a-ui.open')
assert.equal(paletteEn.data.label, 'Open A2A Console')
paletteEn.data.run()
assert.equal(navigations.at(-1), '/a2a')
assert.ok(eventSubs.some(sub => sub.type === 'plugin.hermes-a2a-ui.task.update'))
assert.ok(eventSubs.some(sub => sub.type === 'plugin.hermes-a2a-ui.traffic.new'))

// Locale switch: the sidebar row (and palette entry) re-register with fresh labels.
activeLocale = 'zh'
assert.equal(localeListeners.length, 1, 'register() must subscribe to locale changes exactly once')
localeListeners[0]()
const navZh = contributions.filter(item => item.area === sdkValues.SIDEBAR_NAV_AREA).at(-1)
const paletteZh = contributions.filter(item => item.area === sdkValues.PALETTE_AREA).at(-1)
assert.equal(navZh.data.path, '/a2a')
assert.equal(navZh.data.label, 'A2A')
assert.equal(paletteZh.data.label, '打开 A2A 控制台')
assert.notEqual(paletteZh, paletteEn, 'the palette entry must be re-registered on a locale switch')

// Vocabulary: en and zh expose the exact same key set.
assert.ok(bundlesRef)
const enKeys = Object.keys(bundlesRef.en).sort()
const zhKeys = Object.keys(bundlesRef.zh).sort()
assert.deepEqual(zhKeys, enKeys)

activeLocale = 'en'
localeListeners[0]()
const paletteBack = contributions.filter(item => item.area === sdkValues.PALETTE_AREA).at(-1)
assert.equal(paletteBack.data.label, 'Open A2A Console', 'switching back must relabel again')

// --- REST surface ------------------------------------------------------------------

const createConsoleApi = module.namespace.createConsoleApi
const rpcMethods = module.namespace.RPC_METHODS
const routePrefixes = module.namespace.BACKEND_ROUTE_PREFIXES
assert.equal(typeof createConsoleApi, 'function')
assert.ok(Array.isArray(rpcMethods) && rpcMethods.length >= 4)
assert.ok(Array.isArray(routePrefixes) && routePrefixes.length >= 8)

const api = createConsoleApi(ctx)
await api.status()
await api.peersProbed()
await api.peerCard('alpha')
await api.discover('http://localhost:9000')
await api.conversations()
await api.conversation('ctx-abc', 200)
await api.call('alpha', 'hello there', '')
await api.exchange('xchg-1')
await api.cancelExchange('xchg-1')
await api.tasks()
await api.tasks('alpha')
await api.cancelTask('task-1')
await api.traffic(200)
await api.clearTraffic()
await api.rpc({ peer: 'alpha', method: 'GetTask', params: { id: 't-1' } })
await api.audit({ direction: 'outbound', peer: 'alpha' })

for (const call of restCalls) {
  assert.ok(call.path.startsWith('/'), `rest path must be relative: ${call.path}`)
  const first = `/${call.path.slice(1).split('?')[0].split('/')[0]}`
  assert.ok(routePrefixes.includes(first), `rest path outside the backend surface: ${call.path}`)
  assert.ok(!call.path.includes('..'), 'rest path must not traverse')
}

const probeCalls = restCalls.filter(call => call.path.startsWith('/peers') || call.path.startsWith('/discover'))
assert.ok(probeCalls.every(call => (call.options.timeoutMs ?? 0) >= 15_000), 'probe endpoints need a generous timeoutMs')

const callBody = restCalls.find(call => call.path === '/call')?.options.body
assert.equal(
  JSON.stringify(callBody),
  JSON.stringify({ peer: 'alpha', message: 'hello there', context_id: '' }),
  'POST /call must carry peer, message and empty context_id'
)

// --- render smoke -------------------------------------------------------------------

function expand(node) {
  if (node === null || node === undefined || typeof node !== 'object') return node
  if (Array.isArray(node)) return node.map(expand)
  if (typeof node.type === 'function' && !sdkComponents.has(node.type)) {
    return expand(node.type(node.props))
  }
  return { ...node, props: { ...node.props, children: expand(node.props?.children) } }
}

function find(node, predicate) {
  if (!node || typeof node !== 'object') return null
  if (Array.isArray(node)) {
    for (const item of node) {
      const hit = find(item, predicate)
      if (hit) return hit
    }
    return null
  }
  if (predicate(node)) return node
  return find(node.props?.children, predicate)
}

function walk(node, visit) {
  if (!node || typeof node !== 'object') return
  if (Array.isArray(node)) {
    node.forEach(item => walk(item, visit))
    return
  }
  visit(node)
  walk(node.props?.children, visit)
}

function textContent(node) {
  if (node === null || node === undefined || node === false) return ''
  if (Array.isArray(node)) return node.map(textContent).join(' ')
  if (typeof node !== 'object') return String(node)
  const props = node.props ?? {}
  const own = [props.title, props.description, props.placeholder, props.label]
    .filter(part => typeof part === 'string')
    .join(' ')
  return `${own} ${textContent(props.children)}`.trim()
}

const sdkComponents = new Set(Object.values(sdkValues))
const renderPage = () => {
  stateCursor = 0
  return expand(route.render())
}

// 1) Loading: skeletons, no crash.
queryMode = 'loading'
const loadingTree = renderPage()
assert.ok(find(loadingTree, node => node.type === sdkValues.Skeleton), 'loading state must render skeletons')
assert.match(textContent(loadingTree), /A2A Console/)

// 2) Backend unavailable: guidance banner + retry.
queryMode = 'down'
const downTree = renderPage()
assert.ok(find(downTree, node => node.props && node.props['data-a2a-backend-down'] === 'true'), 'backend-down banner missing')
assert.match(textContent(downTree), /plugins\.enabled/)
assert.match(textContent(downTree), /Restart the gateway/)

// 3) Empty data: no peers configured.
queryMode = 'ready'
FIXTURES.peers = { available: true, count: 0, peers: [], probes: [] }
const emptyTree = renderPage()
assert.match(textContent(emptyTree), /No peers configured/)
assert.match(textContent(emptyTree), /a2a_agents/)
FIXTURES.peers = {
  available: true,
  count: 2,
  peers: [
    { name: 'alpha', url: 'peer-alpha-label', auth_type: 'bearer', auth_configured: true, timeout: 5, capabilities: ['research'] },
    { name: 'beta', url: 'peer-beta-label', auth_type: null, auth_configured: false, timeout: 4, capabilities: [] }
  ],
  probes: [
    { name: 'alpha', url: 'peer-alpha-label', reachable: true, latency_ms: 12.5, protocol: '1.0', agent_name: '<script>alert(1)</script>', findings: [] },
    { name: 'beta', url: 'peer-beta-label', reachable: false, error: { kind: 'timeout', message: 'request timed out' } }
  ]
}

// 4) With data: status strip, peer cards, untrusted text rendered verbatim as text.
const dataTree = renderPage()
assert.ok(find(dataTree, node => node.props && node.props['data-a2a-status'] === 'ok'), 'status strip missing')
assert.match(textContent(dataTree), /alpha/)
assert.match(textContent(dataTree), /peer-alpha-label/)
assert.match(textContent(dataTree), /<script>alert\(1\)<\/script>/, 'peer card name must be rendered as text')
const visitedProps = []
walk(dataTree, node => visitedProps.push(...Object.keys(node.props ?? {})))
assert.ok(!visitedProps.includes('dangerouslySetInnerHTML'), 'untrusted content must never be spliced into HTML')

// Conversations tab renders the persisted thread; peer text stays plain text.
const tabsNode = find(dataTree, node => node.type === sdkValues.Tabs)
assert.ok(tabsNode && typeof tabsNode.props.onValueChange === 'function')
stateValues.set(1, 'conversations') // useState #1 in the page is the active tab
stateValues.set(2, 'ctx-abc') // useState #0 inside ConversationsTab is the active context
const conversationsTree = renderPage()
assert.match(textContent(conversationsTree), /ctx-abc/)
assert.match(textContent(conversationsTree), /<img src=x onerror=alert\(1\)>/, 'peer message must be rendered as text')
assert.match(textContent(conversationsTree), /This conversation was started by an inbound peer message/)
assert.ok(find(conversationsTree, node => node.type === sdkValues.Textarea), 'the conversation input must be present')
stateValues.clear()

process.stdout.write(JSON.stringify({
  plugin: { id: plugin.id, name: plugin.name, version: plugin.version },
  route: route.data.path,
  sidebar: { path: navEn.data.path, label: navEn.data.label, codicon: navEn.data.codicon },
  palette: { id: paletteEn.data.id, label: paletteEn.data.label, navigation: navigations.at(-1) },
  paletteZhLabel: paletteZh.data.label,
  localeSwitchReregistered: true,
  eventSubscriptions: eventSubs.map(sub => sub.type).sort(),
  i18nLocales: Object.keys(bundlesRef).sort(),
  enKeys,
  enKeyCount: enKeys.length,
  zhKeysMatchEn: true,
  rpcMethods,
  backendRoutePrefixes: routePrefixes,
  restPaths: restCalls.map(call => call.path),
  restTimeouts: restCalls.map(call => call.options.timeoutMs ?? null),
  renderSmoke: {
    loadingSkeleton: true,
    backendDownBanner: true,
    emptyPeers: true,
    dataStatusStrip: true,
    untrustedTextAsText: true,
    conversationsThread: true
  }
}))

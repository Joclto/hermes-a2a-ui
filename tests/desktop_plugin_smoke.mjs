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

// Manual fake timers (ctx.setTimeout / ctx.setInterval): tests fire them by hand.
const timerHeap = []
let timerSeq = 0
function makeTimer(id, fn, ms, repeat) {
  const timer = { id, fn, ms, repeat, cleared: false }
  timerHeap.push(timer)
  return timer
}
// Fire every pending timer of the given kind exactly once (per call).
const timersOf = kind => timerHeap.filter(timer => !timer.cleared && (kind === 'interval' ? timer.repeat : !timer.repeat))
const fireTimersOf = kind => {
  for (const timer of timersOf(kind)) {
    if (timer.cleared) continue
    if (!timer.repeat) timer.cleared = true
    timer.fn()
  }
}

const FIXTURES = {
  status: {
    available: true,
    platform_enabled: true,
    plugin_version: '0.1.4',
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
  },
  // Optional per-context-id thread fixtures (fall back to FIXTURES.thread when unset).
  threads: null,
  // Optional per-id exchange views / failures (fall back to FIXTURES.exchange when unset).
  exchanges: null,
  exchangeErrors: null,
  // Optional /tasks fixtures (fall back to undefined when unset).
  tasks: null,
  peerTasks: null
}

function statusDownFixture() {
  return { available: false, reason: 'built-in A2A platform plugin is not importable' }
}

function fixtureFor(queryKey) {
  const kind = queryKey[1]
  if (kind === 'status') return queryMode === 'down' ? statusDownFixture() : FIXTURES.status
  if (kind === 'peers') return FIXTURES.peers
  if (kind === 'conversations') return FIXTURES.conversations
  if (kind === 'conversation') return (FIXTURES.threads && FIXTURES.threads[queryKey[2]]) || FIXTURES.thread
  if (kind === 'exchange') return FIXTURES.exchange
  if (kind === 'tasks' && queryKey[2] === undefined && FIXTURES.tasks) return FIXTURES.tasks
  if (kind === 'tasks' && queryKey[2] === 'peer' && queryKey[3] && FIXTURES.peerTasks) return FIXTURES.peerTasks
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
  // Minimal nanostores: atoms carry plain listener sets; computed derives from
  // its source atom at read time (enough for the plugin's boolean flip).
  atom: initial => {
    let value = initial
    const listeners = new Set()
    return {
      get: () => value,
      set: next => {
        value = next
        for (const listener of listeners) listener(value)
      },
      subscribe: listener => {
        listeners.add(listener)
        listener(value)
        return () => listeners.delete(listener)
      }
    }
  },
  computed: (sourceAtom, derive) => {
    // nanostores' computed accepts an atom or an array of atoms; the plugin
    // uses the single-atom form.
    const sources = Array.isArray(sourceAtom) ? sourceAtom : [sourceAtom]
    const deriveAll = () => derive(...sources.map(atom => atom.get()))
    return {
      get: deriveAll,
      subscribe: listener => {
        const emit = () => listener(deriveAll())
        const unsubs = sources.map(atom => atom.subscribe(emit))
        emit()
        return () => unsubs.forEach(unsub => unsub())
      },
      set: () => {
        throw new Error('computed atoms are read-only')
      }
    }
  },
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
    if (options.enabled === false) return { data: undefined, isLoading: false, error: null, refetch: () => {} }
    if (options.queryKey[1] === 'exchange') {
      const id = String(options.queryKey[2] ?? '')
      const failure = FIXTURES.exchangeErrors && FIXTURES.exchangeErrors[id]
      if (failure) return { data: undefined, isLoading: false, error: failure, refetch: () => {} }
      if (FIXTURES.exchanges && Object.hasOwn(FIXTURES.exchanges, id)) {
        return { data: FIXTURES.exchanges[id] ?? null, isLoading: false, error: null, refetch: () => {} }
      }
    }
    const data = fixtureFor(options.queryKey)
    return { data, isLoading: false, error: null, refetch: () => {} }
  },
  useValue: atom => atom.get()
}

const reactValues = {
  // Effects run at their call position during the stub render; a state write they
  // perform is observed by the NEXT render, matching React's effect-then-rerender flow.
  useEffect: fn => {
    if (typeof fn === 'function') fn()
  },
  useMemo: fn => fn(),
  useState: initial => {
    const index = stateCursor++
    if (!stateValues.has(index)) {
      stateValues.set(index, typeof initial === 'function' ? initial() : initial)
    }
    return [stateValues.get(index), value => {
      stateValues.set(index, typeof value === 'function' ? value(stateValues.get(index)) : value)
    }]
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
const disposers = []
let timerIdSeq = 0
let restResponder = null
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
    const dispose = () => {
      const at = contributions.indexOf(contribution)
      if (at !== -1) contributions.splice(at, 1)
    }
    disposers.push(dispose)
    return dispose
  },
  registerMany: values => {
    contributions.push(...values)
    const dispose = () => {
      for (const value of values) {
        const at = contributions.indexOf(value)
        if (at !== -1) contributions.splice(at, 1)
      }
    }
    disposers.push(dispose)
    return dispose
  },
  rest: async (path, options = {}) => {
    restCalls.push({ path, options })
    if (restResponder) return restResponder(path, options)
    return {}
  },
  onEvent: (type, listener) => {
    eventSubs.push({ type, listener })
    const dispose = () => {
      const at = eventSubs.findIndex(sub => sub.listener === listener)
      if (at !== -1) eventSubs.splice(at, 1)
    }
    disposers.push(dispose)
    return dispose
  },
  onDispose: fn => {
    disposers.push(fn)
  },
  setTimeout: (fn, ms) => {
    timerIdSeq += 1
    const timer = makeTimer(timerIdSeq, fn, ms, false)
    return () => {
      timer.cleared = true
    }
  },
  setInterval: (fn, ms) => {
    timerIdSeq += 1
    const timer = makeTimer(timerIdSeq, fn, ms, true)
    return () => {
      timer.cleared = true
    }
  },
  storage: {
    get: (_key, fallback) => fallback,
    remove: () => {},
    set: () => {}
  }
}

// Emit a gateway event to the plugin's live subscriptions (like the app's tap).
const emitToPlugin = (type, payload) => {
  for (const sub of [...eventSubs]) {
    if (sub.type === type || sub.type === '*') {
      sub.listener({ type, payload })
    }
  }
}
const listenerCount = type => eventSubs.filter(sub => sub.type === type).length
const emitTaskUpdate = (exchangeId, state) =>
  emitToPlugin('plugin.hermes-a2a-ui.task.update', { exchange_id: exchangeId, state })

// Await the microtask queue so async rest handlers settle deterministically.
const settle = () => new Promise(resolve => setTimeout(resolve, 0))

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

// Snapshot the register + REST-surface state before the render smoke and the
// running-state blocks re-register and dispose: the summary must describe the
// original registration.
const registeredAt = {
  eventSubscriptions: eventSubs.map(sub => sub.type).sort(),
  restPaths: restCalls.map(call => call.path),
  restTimeouts: restCalls.map(call => call.options.timeoutMs ?? null)
}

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

// --- exchange view + session-list rendering (R1–R11) ----------------------------------

const QUESTION = 'observed question text'
const REPLY = 'observed final answer text'
const progressFixture = [
  { seq: 1, kind: 'task', state: 'submitted', text: '' },
  { seq: 2, kind: 'status', state: 'working', text: '' },
  { seq: 3, kind: 'artifact', state: 'working', text: REPLY },
  { seq: 4, kind: 'status', state: 'completed', text: '' }
]
const workingExchangeFixture = {
  exchange_id: 'xchg-1',
  state: 'working',
  context_id: 'ctx-abc',
  reply: '',
  artifacts: [],
  error: {},
  progress: []
}
const completedExchangeFixture = {
  exchange_id: 'xchg-1',
  state: 'completed',
  context_id: 'ctx-abc',
  reply: REPLY,
  artifacts: [],
  error: {},
  progress: progressFixture
}
const questionThreadFixture = {
  available: true,
  context_id: 'ctx-abc',
  count: 1,
  messages: [{ ts: 1_700_000_000, role: 'user', text: QUESTION, task_id: 'task-1' }]
}
const twoConversations = {
  available: true,
  count: 2,
  conversations: [
    { context_id: 'ctx-abc', message_count: 2, first_ts: 1_700_000_000, last_ts: 1_700_000_500, direction: 'outbound', peer: 'peer-alpha-label', origin: 'panel' },
    { context_id: 'ctx-def', message_count: 1, first_ts: 1_700_000_100, last_ts: 1_700_000_200, direction: 'inbound', peer: null, origin: null }
  ]
}

function countOccurrences(haystack, needle) {
  let count = 0
  let at = haystack.indexOf(needle)
  while (at !== -1) {
    count += 1
    at = haystack.indexOf(needle, at + needle.length)
  }
  return count
}

// The exchange payload's reply box: exact class + plain-text child, so the thread's own
// message body (a different class with a role label above it) never matches.
const REPLY_BOX_CLASS = 'whitespace-pre-wrap break-words rounded-md border p-2 text-sm'
const payloadReplyBox = (tree, reply) => find(
  tree,
  node => node.props?.children === reply && node.props?.className === REPLY_BOX_CLASS
)

const conversationRows = tree => {
  const rows = []
  walk(tree, node => {
    if (node.type === 'button' && typeof node.props?.className === 'string' &&
        node.props.className.includes('px-2 py-1.5')) rows.push(node)
  })
  return rows
}

const arcSpans = tree => {
  const spans = []
  walk(tree, node => {
    if (node.type === 'span' && typeof node.props?.className === 'string' &&
        node.props.className.split(' ').includes('arc-border') &&
        node.props.className.split(' ').includes('arc-row')) spans.push(node)
  })
  return spans
}
const rowHasArc = row => Boolean(find(row, node => node.type === 'span' &&
  typeof node.props?.className === 'string' && node.props.className.includes('arc-border')))

const conversationsWith = list => ({ available: true, count: list.length, conversations: list })

// R1 — terminal exchange whose answer already sits in the thread: the answer renders
// exactly once (as the role-labeled agent message), the question renders, and the
// progress collapsible stays.
FIXTURES.conversations = conversationsWith([twoConversations.conversations[0]])
FIXTURES.thread = {
  available: true,
  context_id: 'ctx-abc',
  count: 2,
  messages: [
    { ts: 1_700_000_000, role: 'user', text: QUESTION, task_id: 'task-1' },
    { ts: 1_700_000_400, role: 'agent', text: REPLY, task_id: 'task-2' }
  ]
}
FIXTURES.exchange = completedExchangeFixture
stateValues.set(1, 'conversations')
stateValues.set(2, 'ctx-abc')
stateValues.set(3, 'xchg-1')
const terminalTree = renderPage()
assert.ok(find(terminalTree, node => node.props && node.props['data-a2a-exchange'] === 'completed'),
  'R1: the terminal exchange view must stay selected')
assert.ok(find(terminalTree, node => node.type === 'details'), 'R1: the progress collapsible must exist')
assert.equal(countOccurrences(textContent(terminalTree), REPLY), 2, 'R1: reply lives only in thread + progress')
const terminalDetails = find(terminalTree, node => node.type === 'details')
assert.equal(countOccurrences(textContent(terminalDetails), REPLY), 1, 'R1: progress repeats the reply once')
assert.equal(payloadReplyBox(terminalTree, REPLY), null, 'R1: the payload reply box must be hidden')
assert.ok(textContent(terminalTree).includes(QUESTION), 'R1: the question must render')
assert.ok(find(terminalTree, node => node.type === 'div' && node.props?.className === 'text-xs font-medium' &&
  node.props.children === 'user'), 'R1: user role label missing')
assert.ok(find(terminalTree, node => node.type === 'div' && node.props?.className === 'text-xs font-medium' &&
  node.props.children === 'agent'), 'R1: agent role label missing')

// R2 — a running exchange: thread (with the question), working hint and cancel stay.
FIXTURES.thread = questionThreadFixture
FIXTURES.exchange = workingExchangeFixture
const workingTree = renderPage()
assert.match(textContent(workingTree), /Working…/)
assert.ok(textContent(workingTree).includes(QUESTION), 'R2: the question must render while working')
assert.ok(textContent(workingTree).includes('Cancel'), 'R2: the cancel button must stay')
FIXTURES.thread = { available: true, context_id: 'ctx-abc', count: 0, messages: [] }
const emptyThreadTree = renderPage()
assert.match(textContent(emptyThreadTree), /Select or start a conversation/, 'R2: an empty thread must not crash')
FIXTURES.thread = questionThreadFixture

// R3 — failed exchange: the failure detail is visible even with only the question around.
FIXTURES.exchange = {
  exchange_id: 'xchg-1',
  state: 'failed',
  context_id: 'ctx-abc',
  reply: '',
  artifacts: [],
  error: { kind: 'http', message: 'call failed - HTTP 503' },
  progress: []
}
const failedTree = renderPage()
assert.match(textContent(failedTree), /Exchange failed/)
assert.match(textContent(failedTree), /HTTP 503/)

// R4 — terminal exchange but the thread lacks the answer (persistence gap): the reply
// box keeps the answer visible.
FIXTURES.exchange = completedExchangeFixture
const gapTree = renderPage()
assert.ok(payloadReplyBox(gapTree, REPLY), 'R4: the reply box must render when the thread lacks the answer')
assert.equal(countOccurrences(textContent(gapTree), REPLY), 2, 'R4: reply box + progress only')

// R5 — selected session row: native active band, never an outline.
FIXTURES.conversations = twoConversations
FIXTURES.exchange = null
stateValues.set(3, '')
const listTree = renderPage()
const rows = conversationRows(listTree)
assert.equal(rows.length, 2, 'R5: both conversation rows must render')
for (const row of rows) {
  assert.ok(!row.props.className.includes('outline'), 'R5: rows must not use outline classes')
}
const selectedRow = rows.find(row => textContent(row).includes('ctx-abc'))
const otherRow = rows.find(row => textContent(row).includes('ctx-def'))
assert.ok(selectedRow, 'R5: selected row missing')
assert.ok(selectedRow.props.className.includes('bg-(--ui-row-active-background)'),
  'R5: selected row must use the native active-band token')
assert.ok(!otherRow.props.className.includes('bg-(--ui-row-active-background)'),
  'R5: unselected rows must not carry the active band')
assert.equal(arcSpans(listTree).length, 0, 'R5: no running arc without a running exchange')

// R6 — running exchange paints the native arc on its own row only, until it terminates.
FIXTURES.exchange = workingExchangeFixture
stateValues.set(3, 'xchg-1')
const arcTree = renderPage()
const arcRows = conversationRows(arcTree)
assert.equal(arcSpans(arcTree).length, 1, 'R6: exactly one row may wear the arc')
const runningRow = arcRows.find(row => textContent(row).includes('ctx-abc'))
const idleRow = arcRows.find(row => textContent(row).includes('ctx-def'))
assert.ok(rowHasArc(runningRow), 'R6: the running row must contain the arc span')
assert.ok(!rowHasArc(idleRow), 'R6: other rows must never contain the arc span')
assert.equal(arcSpans(arcTree)[0].props['aria-hidden'], 'true')
FIXTURES.exchange = { ...workingExchangeFixture, state: 'completed' }
const settledTree = renderPage()
assert.equal(arcSpans(settledTree).length, 0, 'R6: the arc must disappear once the exchange is terminal')
FIXTURES.exchange = null

// R7 — remount adoption: the page unmounts on navigation, so a fresh mount starts with
// empty component state; the list's active_exchange_id re-adopts the in-flight exchange.
FIXTURES.conversations = conversationsWith([
  { ...twoConversations.conversations[0], active_exchange_id: 'xchg-1' },
  twoConversations.conversations[1]
])
FIXTURES.thread = questionThreadFixture
FIXTURES.exchange = workingExchangeFixture
stateValues.clear()
stateValues.set(1, 'conversations') // the user re-opened the conversations tab
const firstPaint = renderPage()
assert.equal(arcSpans(firstPaint).length, 1,
  'R7: the arc must follow active_exchange_id before any adoption happened')
const remountTree = renderPage() // the adoption effect committed; React re-renders at once
const adoptedRow = conversationRows(remountTree).find(row => textContent(row).includes('ctx-abc'))
assert.ok(adoptedRow.props.className.includes('bg-(--ui-row-active-background)'),
  'R7: the adopted conversation must be selected')
assert.equal(arcSpans(remountTree).length, 1, 'R7: exactly the running row wears the arc')
assert.ok(find(remountTree, node => node.props && node.props['data-a2a-exchange'] === 'working'),
  'R7: the exchange view must be adopted')
assert.match(textContent(remountTree), /Working…/)
assert.ok(textContent(remountTree).includes('Cancel'), 'R7: the cancel button must be adopted')
assert.ok(textContent(remountTree).includes(QUESTION), 'R7: the thread must show the question')

// R8 — the exchange completes: the list field clears, the arc disappears, and the answer
// shows exactly once (thread message; the payload box hides like R1).
FIXTURES.conversations = conversationsWith([
  { ...twoConversations.conversations[0], active_exchange_id: '' },
  twoConversations.conversations[1]
])
FIXTURES.thread = {
  available: true,
  context_id: 'ctx-abc',
  count: 2,
  messages: [
    { ts: 1_700_000_000, role: 'user', text: QUESTION, task_id: 'task-1' },
    { ts: 1_700_000_400, role: 'agent', text: REPLY, task_id: 'task-2' }
  ]
}
FIXTURES.exchange = completedExchangeFixture
const settledAfterAdoption = renderPage()
assert.equal(arcSpans(settledAfterAdoption).length, 0,
  'R8: the arc must disappear once active_exchange_id clears')
assert.equal(payloadReplyBox(settledAfterAdoption, REPLY), null,
  'R8: no duplicate reply box beside the thread answer')
assert.equal(countOccurrences(textContent(settledAfterAdoption), REPLY), 2,
  'R8: the reply lives only in the thread and the progress list')

// R9 — manual adoption: with only a terminal exchange held locally, clicking the row
// that carries active_exchange_id adopts its in-flight exchange.
FIXTURES.exchanges = {
  'xchg-1': completedExchangeFixture,
  'xchg-2': { ...workingExchangeFixture, exchange_id: 'xchg-2', context_id: 'ctx-def' }
}
FIXTURES.conversations = conversationsWith([
  { ...twoConversations.conversations[0], active_exchange_id: '' },
  { ...twoConversations.conversations[1], active_exchange_id: 'xchg-2' }
])
const beforeClick = renderPage()
assert.equal(arcSpans(beforeClick).length, 1,
  'R9: only the listed running row wears the arc before the click')
const defRow = conversationRows(beforeClick).find(row => textContent(row).includes('ctx-def'))
assert.ok(defRow, 'R9: the running row must render')
defRow.props.onClick()
const manualTree = renderPage()
assert.ok(find(manualTree, node => node.props && node.props['data-a2a-exchange'] === 'working'),
  'R9: clicking the row must adopt its exchange view')
assert.match(textContent(manualTree), /Working…/)
assert.equal(arcSpans(manualTree).length, 1, 'R9: the adopted row keeps the arc')
FIXTURES.exchanges = null

// R10 — the adopted exchange id 404s (record gone, e.g. after a gateway restart): the
// local exchange is dropped silently, no toast fires, and the page keeps rendering.
FIXTURES.exchangeErrors = { 'xchg-gone': new Error('404: {"detail":"unknown exchange"}') }
FIXTURES.conversations = conversationsWith([
  { ...twoConversations.conversations[0], active_exchange_id: 'xchg-gone' },
  twoConversations.conversations[1]
])
FIXTURES.thread = questionThreadFixture
FIXTURES.exchange = null
stateValues.clear()
stateValues.set(1, 'conversations')
renderPage() // the mount adopts the listed id
const goneTree = renderPage() // the exchange query answers 404; the clear effect fires
assert.equal(notifications.length, 0, 'R10: a 404 exchange must not toast an error')
assert.ok(!find(goneTree, node => node.props && node.props['data-a2a-exchange']),
  'R10: the dead exchange view must be dropped')
assert.equal(conversationRows(goneTree).length, 2, 'R10: the page must keep rendering the list')
const goneRerender = renderPage() // a stale list must not re-adopt the dead id
assert.ok(!find(goneRerender, node => node.props && node.props['data-a2a-exchange']),
  'R10: the dead id must not be re-adopted from the stale list')
FIXTURES.exchangeErrors = null

// R11 — "New conversation" suppresses auto-adoption for the rest of the mount: the
// listed running exchange must not grab the selection, but clicking its row still adopts.
FIXTURES.conversations = conversationsWith([
  { ...twoConversations.conversations[0] }, // nothing running at mount time
  twoConversations.conversations[1]
])
FIXTURES.thread = { available: true, context_id: 'ctx-abc', count: 0, messages: [] }
FIXTURES.exchange = workingExchangeFixture
stateValues.clear()
stateValues.set(1, 'conversations')
const blankTree = renderPage()
const newButton = find(blankTree,
  node => node.type === sdkValues.Button && node.props.children === 'New conversation')
assert.ok(newButton, 'R11: the new-conversation button must render')
newButton.props.onClick()
FIXTURES.conversations = conversationsWith([
  { ...twoConversations.conversations[0], active_exchange_id: 'xchg-1' },
  twoConversations.conversations[1]
])
const suppressedTree = renderPage()
assert.ok(!find(suppressedTree, node => node.props && node.props['data-a2a-exchange']),
  'R11: no exchange view may be adopted after New conversation')
assert.ok(!textContent(suppressedTree).includes('Working…'), 'R11: no working hint after New conversation')
assert.ok(!textContent(suppressedTree).includes('Cancel'), 'R11: no cancel button after New conversation')
assert.ok(!conversationRows(suppressedTree).some(row => row.props.className.includes('bg-(--ui-row-active-background)')),
  'R11: the selection must stay cleared')
assert.equal(arcSpans(suppressedTree).length, 1,
  'R11: the backend-driven arc still marks the running row')
const listedRow = conversationRows(suppressedTree).find(row => textContent(row).includes('ctx-abc'))
listedRow.props.onClick()
const manualAfterNew = renderPage()
assert.ok(find(manualAfterNew, node => node.props && node.props['data-a2a-exchange'] === 'working'),
  'R11: clicking the row must still adopt the exchange after New conversation')
assert.match(textContent(manualAfterNew), /Working…/)
FIXTURES.exchange = null

// R12–R16 — selection ownership, panel scoping and one-shot terminal handling.
// Three conversations: ctx-abc (A), ctx-def (B), ctx-ghi (C), each with a
// distinguishable thread.
const threeConversations = conversationsWith([
  { context_id: 'ctx-abc', message_count: 2, first_ts: 1_700_000_000, last_ts: 1_700_000_500, direction: 'outbound', peer: 'peer-alpha-label', origin: 'panel' },
  { context_id: 'ctx-def', message_count: 1, first_ts: 1_700_000_100, last_ts: 1_700_000_200, direction: 'inbound', peer: null, origin: null },
  { context_id: 'ctx-ghi', message_count: 1, first_ts: 1_700_000_150, last_ts: 1_700_000_250, direction: 'inbound', peer: null, origin: null }
])
FIXTURES.threads = {
  'ctx-abc': { available: true, context_id: 'ctx-abc', count: 1, messages: [{ ts: 1_700_000_000, role: 'user', text: 'thread A message', task_id: 'task-a' }] },
  'ctx-def': { available: true, context_id: 'ctx-def', count: 1, messages: [{ ts: 1_700_000_100, role: 'user', text: 'thread B message', task_id: 'task-b' }] },
  'ctx-ghi': { available: true, context_id: 'ctx-ghi', count: 1, messages: [{ ts: 1_700_000_150, role: 'user', text: 'thread C message', task_id: 'task-c' }] }
}
const selectedRowOf = tree => conversationRows(tree).find(row =>
  row.props.className.includes('bg-(--ui-row-active-background)'))
const cancelButton = tree => find(tree, node => node.type === sdkValues.Button && node.props.children === 'Cancel')

// R12 — a held completed exchange on A must not yank the selection back: clicking B
// keeps B selected, renders B's thread, and shows neither A's panel nor its payload.
FIXTURES.conversations = threeConversations
FIXTURES.exchange = completedExchangeFixture // belongs to ctx-abc
stateValues.clear()
stateValues.set(1, 'conversations')
stateValues.set(2, 'ctx-abc')
stateValues.set(3, 'xchg-1')
renderPage() // the one-shot terminal handling fires here
const r12Held = renderPage() // guard committed; A selected with its panel
assert.ok(find(r12Held, node => node.props && node.props['data-a2a-exchange'] === 'completed'),
  'R12: the panel must show while A is selected')
conversationRows(r12Held).find(row => textContent(row).includes('ctx-def')).props.onClick()
const r12Tree = renderPage()
const r12Selected = selectedRowOf(r12Tree)
assert.ok(r12Selected && textContent(r12Selected).includes('ctx-def'),
  'R12: the selection must stay on ctx-def after the effects ran')
assert.ok(textContent(r12Tree).includes('thread B message'), 'R12: thread B must render')
assert.ok(!textContent(r12Tree).includes('thread A message'), 'R12: thread A must not render')
assert.ok(!find(r12Tree, node => node.props && node.props['data-a2a-exchange']),
  'R12: no exchange view may render for A while B is selected')
assert.ok(!textContent(r12Tree).includes(REPLY), 'R12: no payload of A may render while B is selected')
const r12Again = renderPage()
assert.ok(textContent(selectedRowOf(r12Again)).includes('ctx-def'),
  'R12: repeated rendering must not move the selection back to A')

// R13 — clicking back to A brings back A's thread and A's exchange panel.
conversationRows(r12Again).find(row => textContent(row).includes('ctx-abc')).props.onClick()
const r13Tree = renderPage()
assert.ok(textContent(selectedRowOf(r13Tree)).includes('ctx-abc'), 'R13: the selection must be back on ctx-abc')
assert.ok(find(r13Tree, node => node.props && node.props['data-a2a-exchange'] === 'completed'),
  'R13: the exchange view must render again on A')
assert.ok(find(r13Tree, node => node.type === 'details'), 'R13: the progress panel must render again')
assert.ok(payloadReplyBox(r13Tree, REPLY), 'R13: the reply box must render (thread A lacks the answer)')
assert.ok(textContent(r13Tree).includes('thread A message'), 'R13: thread A must render')

// R14 — a running exchange belongs to its own conversation: away on B neither the
// working hint nor the cancel button renders (the arc stays), back on A both return.
FIXTURES.conversations = threeConversations
FIXTURES.exchange = workingExchangeFixture // running on ctx-abc
stateValues.clear()
stateValues.set(1, 'conversations')
stateValues.set(2, 'ctx-abc')
stateValues.set(3, 'xchg-1')
const r14Home = renderPage()
assert.ok(textContent(r14Home).includes('Working…') && cancelButton(r14Home),
  'R14: working hint and cancel must render while A is selected')
conversationRows(r14Home).find(row => textContent(row).includes('ctx-def')).props.onClick()
const r14Away = renderPage()
assert.ok(textContent(selectedRowOf(r14Away)).includes('ctx-def'), 'R14: the selection must move to ctx-def')
assert.ok(!textContent(r14Away).includes('Working…'), 'R14: no working hint while B is selected')
assert.ok(!cancelButton(r14Away), 'R14: no cancel button while B is selected')
const r14ArcRow = conversationRows(r14Away).find(row => textContent(row).includes('ctx-abc'))
assert.ok(rowHasArc(r14ArcRow), 'R14: the running row must keep its arc while B is selected')
conversationRows(r14Away).find(row => textContent(row).includes('ctx-abc')).props.onClick()
const r14Back = renderPage()
assert.ok(textContent(r14Back).includes('Working…') && cancelButton(r14Back),
  'R14: working hint and cancel must come back on A')

// R15 — the one-time follow: the exchange completes onto a different final conversation.
const movedCompletion = {
  exchange_id: 'xchg-1',
  state: 'completed',
  context_id: 'ctx-ghi', // the peer returned another conversation
  reply: REPLY,
  artifacts: [],
  error: {},
  progress: progressFixture
}
// Scenario 1 — the user is still on A when the exchange lands: the selection follows
// to C exactly once and never snaps back.
FIXTURES.conversations = conversationsWith([
  { ...threeConversations.conversations[0], active_exchange_id: 'xchg-1' },
  threeConversations.conversations[1],
  threeConversations.conversations[2]
])
FIXTURES.exchange = workingExchangeFixture
stateValues.clear()
stateValues.set(1, 'conversations')
renderPage() // the adoption effect claims the listed exchange (origin = A)
const r15aRunning = renderPage()
assert.ok(textContent(selectedRowOf(r15aRunning)).includes('ctx-abc'),
  'R15: the adopted exchange must start selected on A')
FIXTURES.exchange = movedCompletion
const r15aFollowed = renderPage() // the follow fires here
const r15aTree = renderPage()
assert.ok(textContent(selectedRowOf(r15aTree)).includes('ctx-ghi'),
  'R15: waiting on A, the selection must follow to the final conversation C')
assert.ok(find(r15aTree, node => node.props && node.props['data-a2a-exchange'] === 'completed'),
  'R15: the exchange panel must show on C')
assert.ok(textContent(r15aTree).includes('thread C message'), 'R15: thread C must render')
const r15aAgain = renderPage()
assert.ok(textContent(selectedRowOf(r15aAgain)).includes('ctx-ghi'), 'R15: the follow must happen only once')
conversationRows(r15aAgain).find(row => textContent(row).includes('ctx-abc')).props.onClick()
const r15aLeft = renderPage()
const r15aLeftAgain = renderPage()
assert.ok(textContent(selectedRowOf(r15aLeftAgain)).includes('ctx-abc'),
  'R15: leaving for A afterwards must not snap back to C')
assert.ok(!find(r15aLeftAgain, node => node.props && node.props['data-a2a-exchange']),
  'R15: A must not show the exchange panel that moved to C')

// Scenario 2 — the user already moved to B before completion: the selection stays on
// B; the panel shows on C and not on A.
FIXTURES.conversations = conversationsWith([
  { ...threeConversations.conversations[0], active_exchange_id: 'xchg-1' },
  threeConversations.conversations[1],
  threeConversations.conversations[2]
])
FIXTURES.exchange = workingExchangeFixture
stateValues.clear()
stateValues.set(1, 'conversations')
renderPage() // adoption
renderPage() // adoption committed
conversationRows(renderPage()).find(row => textContent(row).includes('ctx-def')).props.onClick()
const r15bAway = renderPage()
assert.ok(textContent(selectedRowOf(r15bAway)).includes('ctx-def'), 'R15: the user must stay on B')
FIXTURES.exchange = movedCompletion
renderPage() // the terminal handling fires; the user is not on A, so no follow
const r15bTree = renderPage()
assert.ok(textContent(selectedRowOf(r15bTree)).includes('ctx-def'),
  'R15: the follow must not fire once the user has left the initiating conversation')
conversationRows(r15bTree).find(row => textContent(row).includes('ctx-ghi')).props.onClick()
const r15bOnC = renderPage()
assert.ok(find(r15bOnC, node => node.props && node.props['data-a2a-exchange'] === 'completed'),
  'R15: the exchange panel must show on the final conversation C')
conversationRows(r15bOnC).find(row => textContent(row).includes('ctx-abc')).props.onClick()
const r15bOnA = renderPage()
const r15bOnAAgain = renderPage()
assert.ok(textContent(selectedRowOf(r15bOnAAgain)).includes('ctx-abc'), 'R15: A must stay selected')
assert.ok(!find(r15bOnAAgain, node => node.props && node.props['data-a2a-exchange']),
  'R15: A must show only its thread, never the moved exchange panel')
assert.ok(textContent(r15bOnAAgain).includes('thread A message'), 'R15: thread A must render on A')

// R16 — with a finished exchange held, clicking rows must not invalidate the list or
// thread queries again: the terminal handling is keyed to (exchange, state), once.
FIXTURES.conversations = threeConversations
FIXTURES.exchange = completedExchangeFixture
stateValues.clear()
stateValues.set(1, 'conversations')
stateValues.set(2, 'ctx-abc')
stateValues.set(3, 'xchg-1')
renderPage() // the one-shot terminal handling fires here
renderPage() // guard committed
const r16Base = renderPage()
const listInvalidations = () => invalidations.filter(entry => entry.queryKey[1] === 'conversations').length
const threadInvalidations = () => invalidations.filter(entry => entry.queryKey[1] === 'conversation').length
const listBefore = listInvalidations()
const threadBefore = threadInvalidations()
assert.ok(listBefore > 0 && threadBefore > 0, 'R16: the terminal handling must have invalidated once')
for (const row of conversationRows(r16Base)) {
  row.props.onClick()
  renderPage()
}
assert.equal(listInvalidations(), listBefore, 'R16: row clicks must not invalidate the list query')
assert.equal(threadInvalidations(), threadBefore, 'R16: row clicks must not invalidate thread queries')
FIXTURES.exchange = null
FIXTURES.threads = null

// R17–R22 — the plugin-level running state: sidebar row relabel/re-register, the
// Conversations tab arc, list reconciliation, the 10 s safety poll, locale
// interaction, and the first-sync retry.

// The latest live chrome (contributions are removed on re-registration).
const liveNav = () => contributions.filter(item => item.area === sdkValues.SIDEBAR_NAV_AREA)
const livePalette = () => contributions.filter(item => item.area === sdkValues.PALETTE_AREA)
const restPathCount = prefix => restCalls.filter(call => call.path.startsWith(prefix)).length

// Reset the world for the running-state block: fresh registration, empty list,
// clean timer heap. NOTE: restResponder is intentionally left as-is — tests that
// stage a list fixture set it (serveFixturesList / serveEmptyList / custom)
// BEFORE calling runningStateSetup; blocks that never touch rest (R17, R18)
// rely on the previous block's responder but make no fetch assertions.
const runningStateSetup = () => {
  for (const dispose of disposers.splice(0)) dispose()
  contributions.length = 0
  timerHeap.length = 0
  restCalls.length = 0
  notifications.length = 0
  plugin.register(ctx)
  return settle()
}

// Default list responder: serve the current FIXTURES.conversations so reconcile
// cycles see the fixture the test staged.
const serveFixturesList = () => {
  restResponder = () => FIXTURES.conversations
}
const serveEmptyList = () => {
  restResponder = () => ({ available: true, count: 0, conversations: [] })
}

// R17 — a non-terminal task.update flips the nav row to the running variant and
// a terminal one flips it back; exactly one row and one palette entry stay live.
runningStateSetup()
assert.equal(liveNav().length, 1, 'R17: registration contributes exactly one nav row')
assert.equal(liveNav()[0].data.label, 'A2A')
assert.equal(liveNav()[0].data.codicon, 'comment-discussion')
emitTaskUpdate('xchg-r17', 'working')
assert.equal(liveNav().length, 1, 'R17: exactly one nav row stays live while running')
assert.equal(liveNav()[0].data.label, 'A2A · running', 'R17: the running row must relabel')
assert.equal(liveNav()[0].data.codicon, 'sync', 'R17: the running row must switch to the sync icon')
assert.equal(livePalette().length, 1, 'R17: exactly one palette entry stays live while running')
assert.equal(livePalette()[0].data.id, 'hermes-a2a-ui.open', 'R17: the palette entry keeps its id')
emitTaskUpdate('xchg-r17', 'completed')
assert.equal(liveNav().length, 1, 'R17: exactly one nav row stays live after the terminal state')
assert.equal(liveNav()[0].data.label, 'A2A', 'R17: the row must restore its idle label')
assert.equal(liveNav()[0].data.codicon, 'comment-discussion', 'R17: the row must restore its idle icon')
assert.equal(livePalette().length, 1, 'R17: exactly one palette entry stays live after the terminal state')

// R18 — the Conversations tab wears the running arc while any exchange is in
// flight, selected or not, and drops it when the set drains.
queryMode = 'ready'
FIXTURES.conversations = twoConversations
runningStateSetup()
stateValues.clear()
const r18Idle = renderPage()
assert.equal(arcSpans(r18Idle).length, 0, 'R18: no tab arc while nothing is running')
assert.ok(!find(r18Idle, node => node.type === sdkValues.TabsTrigger &&
  typeof node.props?.className === 'string' && node.props.className.includes('relative')),
  'R18: the trigger must not carry relative while idle')
emitTaskUpdate('xchg-r18', 'queued')
const r18Running = renderPage()
const r18Trigger = find(r18Running, node => node.type === sdkValues.TabsTrigger &&
  textContent(node).includes('Conversations'))
assert.ok(r18Trigger, 'R18: the Conversations trigger must render')
assert.ok(r18Trigger.props.className.includes('relative'), 'R18: the trigger must carry relative while running')
assert.ok(rowHasArc(r18Trigger), 'R18: the Conversations tab must wear the arc while running')
assert.ok(textContent(r18Trigger).includes('Conversations'), 'R18: the tab label must stay')
// A second update for another exchange must not re-register chrome (no membership flip).
const chromeCountMidRun = contributions.length
emitTaskUpdate('xchg-r18b', 'working')
assert.equal(contributions.length, chromeCountMidRun,
  'R18: an id-level set change must not re-register the chrome')
// The tab arc does not depend on the tab being selected.
stateValues.set(1, 'tasks') // switch the page to another tab
const r18OtherTab = renderPage()
const r18OtherTrigger = find(r18OtherTab, node => node.type === sdkValues.TabsTrigger &&
  textContent(node).includes('Conversations'))
assert.ok(rowHasArc(r18OtherTrigger), 'R18: the arc must show while another tab is selected')
stateValues.set(1, 'conversations')
emitTaskUpdate('xchg-r18', 'completed')
emitTaskUpdate('xchg-r18b', 'failed')
const r18Settled = renderPage()
assert.equal(arcSpans(r18Settled).length, 0, 'R18: the arc must drop when the set drains')

// R19 — no events at all: registration reconciles against the list. A row with
// active_exchange_id seeds the set (running chrome + tab arc); a later clean
// list clears everything.
FIXTURES.conversations = conversationsWith([
  { ...twoConversations.conversations[0], active_exchange_id: 'xchg-r19' },
  twoConversations.conversations[1]
])
serveFixturesList()
await runningStateSetup()
assert.equal(restPathCount('/conversations'), 1,
  'R19: registration must reconcile once against the list')
assert.equal(liveNav()[0].data.label, 'A2A · running', 'R19: the seeded set must flip the nav row')
const r19RunningPage = renderPage()
const r19Trigger = find(r19RunningPage, node => node.type === sdkValues.TabsTrigger &&
  textContent(node).includes('Conversations'))
assert.ok(rowHasArc(r19Trigger), 'R19: the tab must wear the arc from the reconciled state')
FIXTURES.conversations = twoConversations
emitToPlugin('gateway.ready', {})
await settle()
assert.equal(restPathCount('/conversations'), 2, 'R19: gateway.ready must trigger a reconcile fetch')
assert.equal(liveNav()[0].data.label, 'A2A', 'R19: a clean list must restore the idle row')
const r19SettledPage = renderPage()
assert.equal(arcSpans(r19SettledPage).length, 0, 'R19: the tab arc must drop from the reconciled state')

// R20 — while the set is non-empty a 10 s interval polls; a list without
// running exchanges drains the set, restores chrome and stops the timer.
// Staging: the list carries the running id BEFORE the debounced reconcile, so
// the set stays non-empty and the safety poll arms.
FIXTURES.conversations = conversationsWith([
  { ...twoConversations.conversations[0], active_exchange_id: 'xchg-r20' },
  twoConversations.conversations[1]
])
serveFixturesList()
await runningStateSetup()
assert.equal(liveNav()[0].data.label, 'A2A · running', 'R20: the staged list seeds the running row')
emitTaskUpdate('xchg-r20-extra', 'working') // an id the list does not know about
const r20Marker = restPathCount('/conversations')
fireTimersOf('timeout') // fires the 1.5 s debounced reconcile
await settle()
assert.ok(restPathCount('/conversations') > r20Marker, 'R20: the debounced reconcile must fetch the list')
assert.equal(liveNav()[0].data.label, 'A2A · running',
  'R20: the reconcile keeps the running row (the list still carries the id)')
assert.equal(timersOf('interval').length, 1, 'R20: a non-empty set must arm the 10 s safety poll')
const r20PollMarker = restPathCount('/conversations')
fireTimersOf('interval') // the poll runs against a list that still carries the id
await settle()
assert.equal(liveNav()[0].data.label, 'A2A · running',
  'R20: the poll keeps the running row while the list still carries the id')
assert.equal(timersOf('interval').length, 1, 'R20: the poll stays armed while the set is non-empty')
FIXTURES.conversations = twoConversations
fireTimersOf('interval') // now the list is clean: the set must drain
await settle()
assert.equal(liveNav()[0].data.label, 'A2A', 'R20: a clean poll must restore the idle row')
assert.equal(timersOf('interval').length, 0, 'R20: the poll must stop once the set drains')
assert.ok(restPathCount('/conversations') - r20PollMarker >= 2, 'R20: exactly the poll fetches happened')

// R21 — switching locale while running must produce the running label of the
// new language (both listeners write the row from the current state). Each
// runningStateSetup re-registration pushes a fresh locale listener; the live
// one is the last.
serveEmptyList()
await runningStateSetup()
emitTaskUpdate('xchg-r21', 'working')
assert.equal(liveNav().length, 1, 'R21: one running row before the locale switch')
assert.equal(liveNav()[0].data.label, 'A2A · running')
activeLocale = 'zh'
localeListeners.at(-1)()
assert.equal(liveNav().length, 1, 'R21: one row stays live across the locale switch')
assert.equal(liveNav()[0].data.label, 'A2A · 进行中', 'R21: the running row must relabel to the new locale')
activeLocale = 'en'
localeListeners.at(-1)()
assert.equal(liveNav()[0].data.label, 'A2A · running', 'R21: switching back restores the en running label')
emitTaskUpdate('xchg-r21', 'canceled')
assert.equal(liveNav()[0].data.label, 'A2A', 'R21: the terminal state restores the idle row')

// R22 — the first sync fails (gateway not up): no error surface, the set stays
// empty, a retry succeeds, and chrome stays idle until then.
FIXTURES.conversations = twoConversations
let r22Attempts = 0
restResponder = () => {
  r22Attempts += 1
  if (r22Attempts === 1) throw new Error('gateway socket not ready')
  return FIXTURES.conversations
}
await runningStateSetup()
assert.equal(r22Attempts, 1, 'R22: only the registration sync fired before the retry')
assert.equal(liveNav()[0].data.label, 'A2A', 'R22: the row must stay idle while unsynced')
assert.equal(notifications.length, 0, 'R22: a failed first sync must not toast')
assert.equal(timersOf('timeout').length, 1, 'R22: exactly the retry timeout must be pending')
fireTimersOf('timeout')
await settle()
assert.equal(r22Attempts, 2, 'R22: the retry must fire once')
assert.equal(liveNav()[0].data.label, 'A2A', 'R22: an empty list keeps the idle row after the retry')
assert.equal(notifications.length, 0, 'R22: the successful retry must not toast either')
assert.equal(timersOf('timeout').length + timersOf('interval').length, 0,
  'R22: no timers stay armed on an empty set')

// R23 — the set drains through a terminal event while the reconcile that follows
// FAILS: the poll must still stop — it follows the set, never a successful fetch.
FIXTURES.conversations = conversationsWith([
  { ...twoConversations.conversations[0], active_exchange_id: 'xchg-r23' },
  twoConversations.conversations[1]
])
serveFixturesList()
await runningStateSetup()
assert.equal(timersOf('interval').length, 1, 'R23: the seeded running id arms the safety poll')
restResponder = () => {
  throw new Error('backend unavailable')
}
emitTaskUpdate('xchg-r23', 'completed')
assert.equal(liveNav()[0].data.label, 'A2A', 'R23: the terminal event restores the idle row')
assert.equal(timersOf('interval').length, 0, 'R23: the poll stops with the set, before any fetch')
fireTimersOf('timeout') // the debounced reconcile now fails
await settle()
assert.equal(timersOf('interval').length, 0, 'R23: the failed reconcile must not re-arm the poll')
assert.equal(timersOf('timeout').length, 0, 'R23: no retry is scheduled after a settled first sync')
assert.equal(notifications.length, 0, 'R23: a failed reconcile must not toast')

// R24 — the Tasks tab: the local inbound area shows the backend's degradation reason
// (no adapter language, no cancel button); the peer task flow is untouched.
FIXTURES.tasks = { available: false, reason: 'the live inbound task store has no public plugin access path' }
FIXTURES.peerTasks = {
  available: true, reachable: true, supported: true, ok: true,
  result: { tasks: [{ id: 'peer-task-9', status: { state: 'TASK_STATE_WORKING', timestamp: 1_700_000_100 }, reply: '' }] }
}
queryMode = 'ready'
stateValues.clear()
stateValues.set(1, 'tasks')
const r24Tree = renderPage()
const r24Text = textContent(r24Tree)
assert.match(r24Text, /Local inbound tasks/, 'R24: the local section header must stay')
assert.match(r24Text, /Local inbound tasks are not available:/, 'R24: the local section must lead with the unavailable note')
assert.ok(!r24Text.includes('Cancel'), 'R24: no cancel button may appear in the Tasks tab')
assert.ok(!r24Text.includes('Adapter'), 'R24: the removed adapter wording must be gone')
stateValues.set(2, 'alpha') // useState #1 inside TasksTab is showPeer
const r24PeerTree = renderPage()
const r24PeerText = textContent(r24PeerTree)
assert.match(r24PeerText, /Peer tasks/, 'R24: the peer toggle renders the peer list')
assert.match(r24PeerText, /peer-task-9/, 'R24: peer task rows render as before')
assert.ok(!r24PeerText.includes('no public plugin access path'),
  'R24: the local reason must not leak into the peer view')
stateValues.clear()
FIXTURES.tasks = null
FIXTURES.peerTasks = null

// Cleanup: dispose everything the last registration leaked into the heap.
for (const dispose of disposers.splice(0)) dispose()

process.stdout.write(JSON.stringify({
  plugin: { id: plugin.id, name: plugin.name, version: plugin.version },
  route: route.data.path,
  sidebar: { path: navEn.data.path, label: navEn.data.label, codicon: navEn.data.codicon },
  palette: { id: paletteEn.data.id, label: paletteEn.data.label, navigation: navigations.at(-1) },
  paletteZhLabel: paletteZh.data.label,
  localeSwitchReregistered: true,
  eventSubscriptions: registeredAt.eventSubscriptions,
  i18nLocales: Object.keys(bundlesRef).sort(),
  enKeys,
  enKeyCount: enKeys.length,
  zhKeysMatchEn: true,
  rpcMethods,
  backendRoutePrefixes: routePrefixes,
  restPaths: registeredAt.restPaths,
  restTimeouts: registeredAt.restTimeouts,
  renderSmoke: {
    loadingSkeleton: true,
    backendDownBanner: true,
    emptyPeers: true,
    dataStatusStrip: true,
    untrustedTextAsText: true,
    conversationsThread: true,
    terminalReplyOnce: true,
    workingExchange: true,
    workingEmptyThread: true,
    failedExchange: true,
    replyBoxWhenThreadMissingReply: true,
    selectedRowActiveBand: true,
    runningArcLifecycle: true,
    activeExchangeAdopted: true,
    arcClearsWhenListFieldClears: true,
    manualAdoptOnClick: true,
    goneExchangeClearedQuietly: true,
    newConversationSuppressesAdoption: true,
    selectionStaysOnSwitchAway: true,
    exchangePanelReturnsOnSwitchBack: true,
    runningPanelScopedToOwnConversation: true,
    terminalFollowMovesOnce: true,
    terminalRefetchFiresOnce: true,
    navRowRunningFlip: true,
    conversationsTabArc: true,
    listReconcileSeedsAndClears: true,
    safetyPollDrainsSet: true,
    localeSwitchWhileRunning: true,
    firstSyncRetriesQuietly: true,
    pollStopsWithoutFetch: true,
    localTasksDegraded: true
  }
}))

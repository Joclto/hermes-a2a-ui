// Hermes A2A UI — the desktop half of the hermes-a2a-ui plugin.
//
// A single disk-plugin ESM file for the Hermes desktop app: one full page at
// /a2a (sidebar row + command palette entry) with six tabs over the plugin's
// own backend namespace (/status, /peers, /call, /conversations, /tasks,
// /traffic, /audit). Every piece of peer data goes through ctx.rest — this
// file never addresses a peer directly, and peer-supplied text is rendered
// verbatim as text nodes (never HTML). Styling uses theme variables and the
// app's UI kit only, so light and dark themes both work unchanged.

import {
  Badge,
  Button,
  CopyButton,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  EmptyState,
  ErrorState,
  Input,
  PALETTE_AREA,
  ROUTES_AREA,
  ScrollArea,
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
  Separator,
  SIDEBAR_NAV_AREA,
  Skeleton,
  StatusDot,
  Tabs,
  TabsList,
  TabsTrigger,
  Textarea,
  atom,
  computed,
  cn,
  fmtDateTime,
  host,
  isSubmitEnter,
  queryClient,
  useMutation,
  usePluginI18n,
  useQuery,
  useValue
} from '@hermes/plugin-sdk'
import { useEffect, useMemo, useState } from 'react'
import { Fragment, jsx, jsxs } from 'react/jsx-runtime'

const VERSION = '0.2.3'
const PLUGIN_ID = 'hermes-a2a-ui'
const PLUGIN_NAME = 'Hermes A2A UI'
const PLUGIN_ROUTE = '/a2a'

// The backend's probe endpoints carry a 15 s serial budget; give ctx.rest room for it.
const PROBE_TIMEOUT_MS = 20_000
const LIST_TIMEOUT_MS = 30_000
// While an exchange is unfinished the panel polls its view every second; the
// task.update event is the primary channel and this is the fallback.
const EXCHANGE_POLL_MS = 1000
const TERMINAL_EXCHANGE_STATES = ['completed', 'failed', 'input-required', 'canceled']
// Plugin-level "running" reconciliation. Debounce before the list refetch that
// follows a task.update burst, and the safety-net cadence while the set is
// non-empty (a missed terminal event — e.g. a gateway restart mid-exchange —
// would otherwise keep the indicators up forever).
const RUNNING_RECONCILE_DELAY_MS = 1500
const RUNNING_RECONCILE_TICK_MS = 10_000
const FIRST_SYNC_RETRY_MS = 2000

// Plugin-level "which exchanges are still running" store (nanostores atom +
// computed): lives outside React so the indicators keep working while the page
// is not mounted. `true` only flips on membership change, so re-registration
// never fires on an unrelated add/remove within the set.
const runningExchangeIds = atom([])
const hasRunningExchange = computed(runningExchangeIds, ids => ids.length > 0)

// JSON-RPC methods the backend forwards for the raw console (v1.0 PascalCase).
export const RPC_METHODS = [
  'SendMessage',
  'GetTask',
  'ListTasks',
  'CancelTask',
  'CreateTaskPushNotificationConfig',
  'GetTaskPushNotificationConfig',
  'ListTaskPushNotificationConfigs',
  'DeleteTaskPushNotificationConfig'
]

// First path segments the console may address on its own backend namespace.
export const BACKEND_ROUTE_PREFIXES = [
  '/status',
  '/peers',
  '/discover',
  '/call',
  '/exchanges',
  '/traffic',
  '/conversations',
  '/tasks',
  '/audit',
  '/rpc'
]

const MUTED = { color: 'var(--ui-text-secondary)' }
const FAINT = { color: 'var(--ui-text-tertiary)' }
const BORDER = { borderColor: 'var(--ui-stroke-secondary)' }

export const bundles = {
  en: {
    title: 'A2A',
    titleFull: 'A2A Console',
    openCommand: 'Open Hermes A2A UI',
    navRunning: 'A2A · running',
    subtitle: 'Console for the built-in A2A (agent-to-agent) platform: peers, conversations, tasks, cards, debug, audit.',
    retry: 'Retry',
    backendUnavailable: 'The A2A console backend is not mounted',
    backendReason: 'Reason',
    backendStep1: '1. Add "hermes-a2a-ui" to plugins.enabled in config.yaml.',
    backendStep2: '2. Restart the gateway so the routes mount.',
    statusInbound: 'Inbound',
    enabled: 'enabled',
    notEnabled: 'not enabled',
    statusPort: 'Port',
    bindLoopback: 'loopback only',
    bindWidened: 'widened',
    statusToken: 'Token',
    tokenConfigured: 'configured',
    tokenMissing: 'not configured',
    statusMetrics: 'Metrics',
    metricsValue: (inbound, outbound) => `${inbound} in / ${outbound} out`,
    tabOverview: 'Overview',
    tabConversations: 'Conversations',
    tabTasks: 'Tasks',
    tabCard: 'Agent card',
    tabTraffic: 'Debug',
    tabAudit: 'Audit',
    peers: 'Peers',
    reprobe: 'Re-probe',
    probing: 'Probing…',
    noPeers: 'No peers configured',
    noPeersHint: 'Peers are configured under a2a_agents in config.yaml.',
    peerAuthOn: 'token',
    peerAuthOff: 'no token',
    peerUnreachable: 'unreachable',
    peerUnknown: 'not probed',
    peerCardName: 'Card name',
    peerProtocol: 'Protocol',
    peerLatency: 'Latency',
    peerCapabilities: 'Capabilities',
    selectPeerHint: 'Select a peer to drive Conversations, Tasks, Agent card and Debug.',
    localInbound: 'Local inbound',
    adapterConnected: 'Adapter connected',
    adapterOffline: 'Adapter offline',
    consoleExchanges: 'Console exchanges',
    trafficRecords: 'Logged requests',
    conversations: 'Conversations',
    newConversation: 'New conversation',
    noConversations: 'No persisted conversations',
    noConversationsHint: 'Start one below; the transcript is persisted and readable by the agent via a2a_history.',
    messagesCount: count => `${count} ${count === 1 ? 'message' : 'messages'}`,
    originPanel: 'panel',
    originAgent: 'agent',
    originInbound: 'inbound',
    threadEmpty: 'Select or start a conversation',
    inputPlaceholder: 'Message the peer…',
    send: 'Send',
    working: 'Working…',
    cancel: 'Cancel',
    sendHint: 'Enter to send, Shift+Enter for a new line.',
    inputRequired: 'The peer needs more input. Answer below to continue.',
    inboundWarning: 'This conversation was started by an inbound peer message. Continuing it sends your text to that peer as this machine, so double-check the content.',
    exchangeWarning: 'Token not sent',
    tokenWithheld: (warning) => `The peer's card names its JSON-RPC interface on a different origin (${warning.rpc_origin}) than the configured address (${warning.configured_origin}), so this call went out without credentials and the peer will probably answer 401. If that is expected, either add ${warning.rpc_origin} as its own peer in a2a_agents (its token is then only ever sent there), or call it from the Debug tab's raw JSON-RPC console with that address — typed addresses never carry credentials and never follow redirects.`,
    exchangeFailed: 'Exchange failed',
    exchangeCanceled: 'Canceled',
    progressLabel: 'Progress',
    conversationPeerMissing: 'Select a peer on the Overview tab first.',
    localTasks: 'Local inbound tasks',
    peerTasks: 'Peer tasks',
    showLocalTasks: 'Local tasks',
    localTasksUnavailable: 'Local inbound tasks are not available:',
    localTasksReason: 'The console no longer reads the running adapter task store: the public plugin surface has no access path to it. Tasks stay with the agent that received them; the Tasks tab still lists the selected peer’s own task list.',
    rawJson: 'Raw JSON',
    peerTasksUnsupported: 'The peer card does not advertise a JSONRPC interface, so its task list is not reachable.',
    peerTasksFailed: 'Peer task listing failed',
    agentCard: 'Agent card',
    cardNoPeer: 'Select a peer to read its Agent Card.',
    cardMissing: 'No card data in this view.',
    cardLoadFailed: 'Card fetch failed',
    discoverTitle: 'Discover by URL',
    discoverHint: 'Fetch an Agent Card from any policy-allowed URL. Nothing is saved and no credentials are sent.',
    discoverRun: 'Fetch',
    discoverUrlLabel: 'URL',
    redirected: (status, target) => `HTTP ${status} redirected to ${target}; redirects are never followed.`,
    cardName: 'Name',
    cardDescription: 'Description',
    cardAddress: 'Address',
    cardProtocol: 'Protocol version',
    cardInterfaces: 'Interfaces',
    cardCapabilities: 'Capabilities',
    cardAuth: 'Auth',
    authDeclared: 'declared',
    authNone: 'none',
    cardSkills: 'Skills',
    findings: 'Conformance findings',
    noFindings: 'No findings',
    severityError: 'error',
    severityWarning: 'warning',
    streamingCap: 'streaming',
    pushCap: 'push notifications',
    bindingLabel: 'binding',
    traffic: 'Request log',
    clearTraffic: 'Clear',
    trafficEmpty: 'No requests yet',
    timeColumn: 'Time',
    targetColumn: 'Target',
    methodColumn: 'Method',
    statusColumn: 'HTTP',
    latencyColumn: 'Latency',
    requestJson: 'Request',
    responseJson: 'Response',
    rawRequest: 'Raw request',
    rawRequestHint: 'Send one whitelisted JSON-RPC method to a configured peer or an ad-hoc URL; the result is recorded below.',
    targetLabel: 'Target',
    manualTarget: 'Manual URL…',
    methodLabel: 'Method',
    paramsLabel: 'Params (JSON)',
    invalidParams: 'Params must be a valid JSON object.',
    sendRequest: 'Send',
    audit: 'Audit log',
    auditEmpty: 'No audit records',
    directionLabel: 'Direction',
    allDirections: 'All directions',
    inboundDirection: 'Inbound',
    outboundDirection: 'Outbound',
    peerFilter: 'Peer',
    peerFilterPlaceholder: 'exact peer name…',
    refresh: 'Refresh',
    summaryColumn: 'Summary',
    notifyCallFailed: 'Sending to the peer failed',
    notifyCancelFailed: 'Canceling the exchange failed',
    notifyRpcFailed: 'The raw request failed',
    notifyClearFailed: 'Clearing the request log failed',
    notifyDiscoverFailed: 'Discovery failed',
    rename: 'Rename',
    renameTitle: 'Rename conversation',
    renameHint: 'Names stay on this machine and are never sent to peers.',
    nameLabel: 'Name',
    save: 'Save',
    restoreAutoTitle: 'Restore auto title',
    untitledConversation: 'Untitled conversation',
    customTitleBadge: 'custom',
    renameFailed: 'Rename failed',
    restoreFailed: 'Restore failed',
    namesUnavailable: reason => (reason
      ? `Custom conversation names are temporarily unavailable: ${reason}`
      : 'Custom conversation names are temporarily unavailable'),
  },
  zh: {
    title: 'A2A',
    titleFull: 'A2A 控制台',
    openCommand: '打开 Hermes A2A UI',
    navRunning: 'A2A · 进行中',
    subtitle: '内置 A2A（智能体对智能体）平台的控制台：对端、对话、任务、名片、调试、审计。',
    retry: '重试',
    backendUnavailable: 'A2A 控制台后端未挂载',
    backendReason: '原因',
    backendStep1: '1. 在 config.yaml 的 plugins.enabled 里加入 "hermes-a2a-ui"。',
    backendStep2: '2. 重启网关，让路由挂载生效。',
    statusInbound: '入站',
    enabled: '已启用',
    notEnabled: '未启用',
    statusPort: '端口',
    bindLoopback: '仅回环',
    bindWidened: '已放宽',
    statusToken: '令牌',
    tokenConfigured: '已配置',
    tokenMissing: '未配置',
    statusMetrics: '指标',
    metricsValue: (inbound, outbound) => `入 ${inbound} / 出 ${outbound}`,
    tabOverview: '概览',
    tabConversations: '对话',
    tabTasks: '任务',
    tabCard: '名片',
    tabTraffic: '调试',
    tabAudit: '审计',
    peers: '对端',
    reprobe: '重新探测',
    probing: '探测中…',
    noPeers: '未配置任何对端',
    noPeersHint: '对端在 config.yaml 的 a2a_agents 里配置。',
    peerAuthOn: '有令牌',
    peerAuthOff: '无令牌',
    peerUnreachable: '不可达',
    peerUnknown: '未探测',
    peerCardName: '名片名称',
    peerProtocol: '协议版本',
    peerLatency: '延迟',
    peerCapabilities: '能力',
    selectPeerHint: '选中一个对端后，对话、任务、名片、调试四个标签页都会跟着它。',
    localInbound: '本机入站',
    adapterConnected: '适配器已连接',
    adapterOffline: '适配器离线',
    consoleExchanges: '控制台交换',
    trafficRecords: '请求记录',
    conversations: '对话',
    newConversation: '新对话',
    noConversations: '还没有持久化的对话',
    noConversationsHint: '在下面发起一条；记录会落盘，智能体可以通过 a2a_history 读到。',
    messagesCount: count => `${count} 条消息`,
    originPanel: '面板',
    originAgent: '智能体',
    originInbound: '入站',
    threadEmpty: '选择或新建一个对话',
    inputPlaceholder: '给对端发消息…',
    send: '发送',
    working: '进行中…',
    cancel: '取消',
    sendHint: 'Enter 发送，Shift+Enter 换行。',
    inputRequired: '对端要求补充输入。在下面继续回复即可。',
    inboundWarning: '这条对话由入站的对端消息发起。继续它等于以本机的名义向对方发消息，请先确认内容。',
    exchangeWarning: '未发送令牌',
    tokenWithheld: (warning) => `对端卡片把 JSON-RPC 接口写在另一个地址（${warning.rpc_origin}），与配置的地址（${warning.configured_origin}）不同，所以本次调用不带凭据发出，对端多半会回 401。如果这是预期情况：把该地址在 a2a_agents 里单独配成一个对端（令牌只会发给它自己），或者在「调试」标签页的原始 JSON-RPC 控制台里手输该地址调用——手输地址不带任何凭据，也不跟随重定向。`,
    exchangeFailed: '交换失败',
    exchangeCanceled: '已取消',
    progressLabel: '进度',
    conversationPeerMissing: '请先在「概览」里选择一个对端。',
    localTasks: '本机入站任务',
    peerTasks: '对端任务',
    showLocalTasks: '本机任务',
    localTasksUnavailable: '本机入站任务不可用：',
    localTasksReason: '控制台不再读取运行中适配器的任务库（插件没有公开访问途径）。任务仍归接收它的智能体可见；「任务」标签继续提供所选对端自己的任务列表。',
    rawJson: '原始 JSON',
    peerTasksUnsupported: '对端名片没有声明 JSONRPC 接口，拿不到它的任务列表。',
    peerTasksFailed: '对端任务列表获取失败',
    agentCard: '对端名片',
    cardNoPeer: '先选择一个对端，再读取它的名片。',
    cardMissing: '这个视图里没有名片数据。',
    cardLoadFailed: '名片获取失败',
    discoverTitle: '按 URL 发现',
    discoverHint: '向任何通过安全策略的地址取一张名片。不保存，也不发送任何凭据。',
    discoverRun: '获取',
    discoverUrlLabel: 'URL',
    redirected: (status, target) => `HTTP ${status} 重定向到 ${target}；一律不跟随重定向。`,
    cardName: '名称',
    cardDescription: '描述',
    cardAddress: '地址',
    cardProtocol: '协议版本',
    cardInterfaces: '接口',
    cardCapabilities: '能力',
    cardAuth: '鉴权',
    authDeclared: '已声明',
    authNone: '无',
    cardSkills: '技能',
    findings: '规范校验结论',
    noFindings: '没有结论',
    severityError: '错误',
    severityWarning: '警告',
    streamingCap: '流式',
    pushCap: '推送通知',
    bindingLabel: '绑定',
    traffic: '请求记录',
    clearTraffic: '清空',
    trafficEmpty: '还没有请求记录',
    timeColumn: '时间',
    targetColumn: '目标',
    methodColumn: '方法',
    statusColumn: 'HTTP',
    latencyColumn: '延迟',
    requestJson: '请求',
    responseJson: '响应',
    rawRequest: '原始请求',
    rawRequestHint: '向后端允许的一个 JSON-RPC 方法发送一次请求，目标可以是配置里的对端或手输地址；结果会进入下面的记录。',
    targetLabel: '目标',
    manualTarget: '手输地址…',
    methodLabel: '方法',
    paramsLabel: '参数（JSON）',
    invalidParams: '参数必须是合法的 JSON 对象。',
    sendRequest: '发送',
    audit: '审计日志',
    auditEmpty: '没有审计记录',
    directionLabel: '方向',
    allDirections: '全部方向',
    inboundDirection: '入站',
    outboundDirection: '出站',
    peerFilter: '对端',
    peerFilterPlaceholder: '精确对端名…',
    refresh: '刷新',
    summaryColumn: '摘要',
    notifyCallFailed: '向对端发送失败',
    notifyCancelFailed: '取消交换失败',
    notifyRpcFailed: '原始请求失败',
    notifyClearFailed: '清空请求记录失败',
    notifyDiscoverFailed: '发现失败',
    rename: '重命名',
    renameTitle: '重命名对话',
    renameHint: '名称只保存在本机，不会发送给对端。',
    nameLabel: '名称',
    save: '保存',
    restoreAutoTitle: '恢复自动标题',
    untitledConversation: '未命名对话',
    customTitleBadge: '自定',
    renameFailed: '重命名失败',
    restoreFailed: '恢复自动标题失败',
    namesUnavailable: reason => (reason
      ? `自定义对话名称暂时不可用：${reason}`
      : '自定义对话名称暂时不可用'),
  }
}

// --- helpers ------------------------------------------------------------------

function makePath(path, params = {}) {
  const search = new URLSearchParams()
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') search.set(key, String(value))
  })
  const query = search.toString()
  return query ? `${path}?${query}` : path
}

function list(value) {
  return Array.isArray(value) ? value : []
}

function text(value) {
  if (value === undefined || value === null) return ''
  return String(value)
}

function toMillis(value) {
  if (typeof value === 'number') return value < 1_000_000_000_000 ? value * 1000 : value
  if (typeof value === 'string' && value.trim()) {
    const numeric = Number(value)
    if (Number.isFinite(numeric)) return numeric < 1_000_000_000_000 ? numeric * 1000 : numeric
    const parsed = Date.parse(value)
    if (!Number.isNaN(parsed)) return parsed
  }
  return null
}

function formatTs(value) {
  const millis = toMillis(value)
  if (millis === null) return text(value)
  try {
    return fmtDateTime.format(new Date(millis))
  } catch (_) {
    return text(value)
  }
}

function jsonText(value) {
  try {
    return JSON.stringify(value, null, 2)
  } catch (_) {
    return text(value)
  }
}

function messageFor(error) {
  if (!error) return ''
  return error instanceof Error ? error.message : String(error)
}

function isRedirectPayload(payload) {
  return Boolean(payload && payload.redirect && typeof payload.redirect === 'object')
}

function describeError(payload, t) {
  if (!payload) return ''
  if (isRedirectPayload(payload)) {
    return t('redirected', payload.redirect.status ?? '', text(payload.redirect.location_host))
  }
  const detail = payload.error
  if (detail && typeof detail === 'object') return text(detail.message)
  if (typeof detail === 'string') return detail
  if (typeof payload.reason === 'string') return payload.reason
  return ''
}

function isNotFound(error) {
  // ctx.rest surfaces HTTP problems as rejected Errors whose message starts with the
  // status ("404: ..."); a statusCode property rides along where the bridge keeps it.
  if (!error) return false
  if (Number(error.statusCode) === 404) return true
  return /^404[:\s]/.test(String(error.message || ''))
}

// ctx.rest rejects HTTP >= 400 with an Error whose message is the status code, a
// colon, and the raw body. The name endpoints answer with a JSON object (400 detail,
// 503 reason), so pull the object back out and prefer its human-readable field.
function restErrorDetail(error, pick = []) {
  if (!error) return ''
  const message = error instanceof Error ? error.message : String(error)
  const start = message.indexOf('{')
  if (start >= 0) {
    try {
      const parsed = JSON.parse(message.slice(start))
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        for (const key of pick) {
          if (typeof parsed[key] === 'string' && parsed[key]) return parsed[key]
        }
      }
    } catch (_) {
      // fall through to the raw message
    }
  }
  return message
}

function conversationTitle(item, t) {
  const title = item && typeof item.title === 'string' && item.title ? item.title : ''
  if (title) return title
  // A row without the `title` field comes from a gateway still running the previous
  // backend (the Desktop copy is refreshed before the gateway restarts): keep the
  // context id as the label, as before. An explicit null is the placeholder.
  if (item && item.title === undefined && item.context_id) return text(item.context_id)
  return t('untitledConversation')
}

function titleIsCustom(item) {
  return Boolean(item && item.title_source === 'custom' &&
    typeof item.title === 'string' && item.title)
}

function shortContextId(contextId) {
  const value = text(contextId)
  if (!value) return ''
  return `…${value.slice(-8)}`
}

// --- REST surface ---------------------------------------------------------------

export function createConsoleApi(ctx) {
  const get = (path, params = {}, timeoutMs = LIST_TIMEOUT_MS) => ctx.rest(makePath(path, params), { timeoutMs })
  const post = (path, body) => ctx.rest(path, { method: 'POST', body })
  const put = (path, body) => ctx.rest(path, { method: 'PUT', body })
  const del = path => ctx.rest(path, { method: 'DELETE' })
  return {
    status: () => get('/status'),
    peersProbed: () => get('/peers', { probe: 1 }, PROBE_TIMEOUT_MS),
    peerCard: name => ctx.rest(makePath(`/peers/${encodeURIComponent(name)}/card`), { timeoutMs: PROBE_TIMEOUT_MS }),
    discover: url => ctx.rest('/discover', { method: 'POST', body: { url }, timeoutMs: PROBE_TIMEOUT_MS }),
    conversations: () => get('/conversations'),
    conversation: (contextId, limit = 200) => get(`/conversations/${encodeURIComponent(contextId)}`, { limit }),
    setConversationName: (contextId, name) => put(`/conversations/${encodeURIComponent(contextId)}/name`, { name }),
    clearConversationName: contextId => del(`/conversations/${encodeURIComponent(contextId)}/name`),
    call: (peer, message, contextId) => post('/call', { peer, message, context_id: contextId || '' }),
    exchange: exchangeId => get(`/exchanges/${encodeURIComponent(exchangeId)}`),
    cancelExchange: exchangeId => post(`/exchanges/${encodeURIComponent(exchangeId)}/cancel`),
    tasks: peerName => (peerName ? get('/tasks', { peer: peerName }, PROBE_TIMEOUT_MS) : get('/tasks')),
    traffic: (limit = 200) => get('/traffic', { limit }),
    clearTraffic: () => ctx.rest('/traffic', { method: 'DELETE' }),
    rpc: payload => post('/rpc', payload),
    audit: (filters = {}) => get('/audit', { limit: 200, ...filters })
  }
}

// --- running-state engine ---------------------------------------------------------
// Plugin-level tracking of in-flight exchanges. The sidebar row and the
// Conversations tab indicator both read `hasRunningExchange`; all timers come
// from `ctx` (scoped to the plugin) and every handle is disposed on unload.
// `ctx.setTimeout`/`ctx.setInterval` return disposer functions, so cancelling
// a pending timer means calling that disposer — never the global clearTimeout.

function applyRunningFromList(setIds, listPayload) {
  // The list's active_exchange_id is authoritative. A failed request never
  // reaches this function, so the previous set survives a transient error.
  const live = new Set()
  for (const item of list(listPayload && listPayload.conversations)) {
    const id = text(item && item.active_exchange_id)
    if (id) live.add(id)
  }
  const previous = [...setIds]
  const changed = previous.length !== live.size || previous.some(id => !live.has(id))
  setIds.clear()
  for (const id of live) setIds.add(id)
  return changed
}

function startRunningStateEngine(ctx) {
  const ids = new Set()
  let firstSyncDone = false
  let retryTimer = null
  let debounceTimer = null
  let pollTimer = null
  let disposed = false

  const publish = () => {
    runningExchangeIds.set([...ids])
  }

  const ensurePollTimer = () => {
    // Safety-net cadence while the set is non-empty (catches a missed terminal
    // event, e.g. a gateway restart mid-exchange); stops when it drains — it
    // follows the set itself, so a failed reconcile can neither leave it running
    // on an empty set nor keep an indicator up without a poll.
    if (ids.size > 0 && pollTimer === null) {
      pollTimer = ctx.setInterval(() => {
        if (disposed) return
        if (ids.size === 0) {
          ensurePollTimer()
          return
        }
        sync()
      }, RUNNING_RECONCILE_TICK_MS)
    } else if (ids.size === 0 && pollTimer !== null) {
      pollTimer()
      pollTimer = null
    }
  }

  const clearRetryTimer = () => {
    if (retryTimer !== null) {
      retryTimer()
      retryTimer = null
    }
  }

  // One reconcile cycle: fetch the list, re-derive the set, publish only on a
  // membership change. A failed fetch keeps the current set untouched; until
  // the first success it also schedules a retry (the gateway may not be up
  // when the plugin registers).
  const sync = async () => {
    if (disposed) return
    let payload
    try {
      payload = await ctx.rest(makePath('/conversations'), { timeoutMs: LIST_TIMEOUT_MS })
    } catch (_) {
      if (!disposed && !firstSyncDone && retryTimer === null) {
        retryTimer = ctx.setTimeout(sync, FIRST_SYNC_RETRY_MS)
      }
      return
    }
    if (disposed) return
    firstSyncDone = true
    clearRetryTimer()
    if (applyRunningFromList(ids, payload)) {
      publish()
    }
    ensurePollTimer()
  }

  // task.update bursts coalesce into one reconcile ~1.5 s after the last event.
  const scheduleAfterEvent = () => {
    if (disposed) return
    if (debounceTimer !== null) {
      debounceTimer()
    }
    debounceTimer = ctx.setTimeout(() => {
      debounceTimer = null
      sync()
    }, RUNNING_RECONCILE_DELAY_MS)
  }

  const onTaskUpdate = ctx.onEvent('plugin.hermes-a2a-ui.task.update', event => {
    const payload = event && event.payload
    const id = text(payload && payload.exchange_id)
    if (!id) return
    if (TERMINAL_EXCHANGE_STATES.includes(payload.state)) {
      ids.delete(id)
    } else {
      ids.add(id)
    }
    publish()
    // The poll follows the set from the event itself: armed as soon as an
    // exchange starts, stopped as soon as the last one ends.
    ensurePollTimer()
    scheduleAfterEvent()
  })

  const onGatewayReady = ctx.onEvent('gateway.ready', () => {
    sync()
  })

  ctx.onDispose(() => {
    disposed = true
    clearRetryTimer()
    if (debounceTimer !== null) {
      debounceTimer()
      debounceTimer = null
    }
    if (pollTimer !== null) {
      pollTimer()
      pollTimer = null
    }
    onTaskUpdate()
    onGatewayReady()
  })

  sync()
}


function Card({ className = '', children, ...rest }) {
  return jsx('section', {
    className: `rounded-md border ${className}`,
    style: BORDER,
    children,
    ...rest
  })
}

function Field({ label, children }) {
  return jsxs('label', {
    className: 'flex min-w-40 flex-1 flex-col gap-1.5',
    children: [
      jsx('span', { className: 'text-xs font-medium', style: MUTED, children: label }),
      children
    ]
  })
}

function SelectBox({ value, onValueChange, placeholder, options }) {
  return jsxs(Select, {
    value: String(value),
    onValueChange,
    children: [
      jsx(SelectTrigger, { children: jsx(SelectValue, { placeholder }) }),
      jsx(SelectContent, {
        children: options.map(option => jsx(SelectItem, {
          value: String(option.value),
          children: option.label
        }, String(option.value)))
      })
    ]
  })
}

function CollapsibleJson({ label, value }) {
  const serialized = jsonText(value)
  return jsxs('details', {
    className: 'min-w-0',
    children: [
      jsxs('summary', {
        className: 'flex cursor-pointer items-center gap-2 text-xs font-medium',
        style: MUTED,
        children: [
          label,
          jsx(CopyButton, { text: serialized, buttonSize: 'xs', showLabel: false, preventDefault: true, stopPropagation: true })
        ]
      }),
      jsx('pre', {
        className: 'mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md border p-2 font-mono text-xs',
        style: BORDER,
        children: serialized
      })
    ]
  })
}

function ErrorLines({ payload, title, t }) {
  const reason = describeError(payload, t)
  return jsxs('div', {
    className: 'space-y-1 rounded-md border p-3 text-sm',
    style: BORDER,
    children: [
      jsx('div', { className: 'font-medium', children: title }),
      reason ? jsx('div', { className: 'break-words text-xs', style: MUTED, children: reason }) : null
    ]
  })
}

// Non-fatal notices (e.g. the token_withheld warning on a cross-origin rpc_url): the
// same bordered box as the other notices (input-required, inboundWarning) — not the
// failure style. Renders while the exchange runs and after it ends. The backend
// serializes an absent warning as {} (a stable JSON shape, not null), so the guard
// keys on `warning.code`; and the wording is reached only through a keyed call —
// never `typeof t(key)`, which on the real host CALLS the interpolator (here with
// undefined) instead of returning it.
function WarningNotice({ warning, t }) {
  if (!warning || typeof warning !== 'object' || !warning.code) return null
  const detail = typeof warning.message === 'string' && warning.message
    ? warning.message
    : (warning.code === 'token_withheld' ? t('tokenWithheld', warning) : '')
  return jsxs('div', {
    className: 'space-y-1 rounded-md border p-2 text-xs',
    style: BORDER,
    children: [
      jsx('div', { className: 'font-medium', style: MUTED, children: t('exchangeWarning') }),
      detail ? jsx('div', { className: 'break-words', style: FAINT, children: detail }) : null
    ]
  })
}

function PageSkeleton() {
  return jsxs('div', {
    className: 'space-y-3',
    children: [
      jsx(Skeleton, { className: 'h-8 w-72' }),
      jsx(Skeleton, { className: 'h-24 w-full' }),
      jsx(Skeleton, { className: 'w-full', style: { height: '16rem' } })
    ]
  })
}

// --- status strip ------------------------------------------------------------------

function UnavailableBanner({ statusQuery, t }) {
  const reason = text(statusQuery.error ? statusQuery.error.message : statusQuery.data?.reason)
  const retry = () => {
    statusQuery.refetch()
  }
  return jsx(Card, {
    className: 'border-dashed p-4',
    'data-a2a-backend-down': 'true',
    children: jsxs('div', {
      className: 'space-y-2',
      children: [
        jsx('div', { className: 'font-medium', children: t('backendUnavailable') }),
        reason
          ? jsxs('div', { className: 'text-xs', style: MUTED, children: [`${t('backendReason')}: `, reason] })
          : null,
        jsx('div', { className: 'text-sm', children: t('backendStep1') }),
        jsx('div', { className: 'text-sm', children: t('backendStep2') }),
        jsx(Button, { variant: 'secondary', size: 'sm', onClick: retry, children: t('retry') })
      ]
    })
  })
}

function StatusChip({ children }) {
  return jsx('span', {
    className: 'rounded-md border px-2 py-0.5 text-xs',
    style: BORDER,
    children
  })
}

function StatusStrip({ status, t }) {
  const metrics = status.metrics && typeof status.metrics === 'object' ? status.metrics : {}
  const chips = [
    jsxs(StatusChip, {
      children: [
        `${t('statusInbound')}: `,
        status.platform_enabled ? t('enabled') : t('notEnabled')
      ]
    }, 'inbound'),
    status.port ? jsxs(StatusChip, { children: [`${t('statusPort')}: `, text(status.port)] }, 'port') : null,
    status.bind_scope
      ? jsxs(StatusChip, {
        children: [text(status.bind_scope) === 'widened' ? t('bindWidened') : t('bindLoopback')]
      }, 'bind')
      : null,
    jsxs(StatusChip, {
      children: [
        `${t('statusToken')}: `,
        status.token_configured ? t('tokenConfigured') : t('tokenMissing')
      ]
    }, 'token'),
    Number.isFinite(Number(metrics.inbound_total)) && Number.isFinite(Number(metrics.outbound_total))
      ? jsxs(StatusChip, {
        children: [
          `${t('statusMetrics')}: `,
          t('metricsValue', Number(metrics.inbound_total) || 0, Number(metrics.outbound_total) || 0)
        ]
      }, 'metrics')
      : null
  ].filter(Boolean)
  return jsx('div', {
    className: 'flex flex-wrap items-center gap-1.5',
    'data-a2a-status': 'ok',
    children: chips
  })
}

// --- overview ---------------------------------------------------------------------

function probeTone(probe) {
  if (!probe) return 'muted'
  if (probe.reachable) return 'good'
  return 'bad'
}

function PeerCard({ entry, probe, selected, onSelect, t }) {
  const caps = list(entry.capabilities)
  const error = probe && probe.error && !probe.reachable
  return jsxs('button', {
    type: 'button',
    onClick: onSelect,
    className: cn(
      'w-full rounded-md border p-3 text-left transition-colors duration-100 hover:transition-none',
      selected && 'outline outline-1'
    ),
    style: BORDER,
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center gap-2',
        children: [
          jsx(StatusDot, { tone: probeTone(probe) }),
          jsx('span', { className: 'font-medium', children: text(entry.name) }),
          probe && probe.reachable
            ? jsx(Badge, { variant: 'outline', children: `${t('peerLatency')}: ${text(probe.latency_ms)}ms` })
            : null,
          error ? jsx(Badge, { variant: 'destructive', children: t('peerUnreachable') }) : null,
          !probe ? jsx(Badge, { variant: 'muted', children: t('peerUnknown') }) : null,
          jsx(Badge, {
            variant: entry.auth_configured ? 'muted' : 'outline',
            children: entry.auth_configured ? t('peerAuthOn') : t('peerAuthOff')
          })
        ]
      }),
      jsx('div', {
        className: 'mt-1 break-all text-xs',
        style: FAINT,
        children: text(entry.url)
      }),
      jsxs('div', {
        className: 'mt-2 flex flex-wrap items-center gap-1.5 text-xs',
        style: MUTED,
        children: [
          probe && probe.agent_name
            ? jsxs(Fragment, { children: [`${t('peerCardName')}: `, text(probe.agent_name)] })
            : null,
          probe && probe.protocol
            ? jsxs(Fragment, { children: [` · ${t('peerProtocol')}: `, text(probe.protocol)] })
            : null
        ]
      }),
      caps.length || (probe && list(probe.findings).length)
        ? jsxs('div', {
          className: 'mt-2 flex flex-wrap items-center gap-1.5',
          children: [
            caps.slice(0, 8).map(cap => jsx(Badge, { variant: 'outline', children: text(cap) }, `cap-${text(cap)}`)),
            probe && list(probe.findings).some(finding => finding && finding.severity === 'error')
              ? jsx(Badge, { variant: 'destructive', children: t('severityError') })
              : null
          ]
        })
        : null
    ]
  }, `peer-${text(entry.name)}`)
}

function OverviewTab({ status, peersQuery, selectedPeer, onSelectPeer, t }) {
  const peers = list(peersQuery.data?.peers)
  const probes = list(peersQuery.data?.probes)
  const probeFor = name => probes.find(probe => probe && probe.name === name)
  const metrics = status?.metrics && typeof status?.metrics === 'object' ? status.metrics : {}
  const consoleCounters = status?.console && typeof status?.console === 'object' ? status.console : {}
  return jsxs('div', {
    className: 'space-y-4',
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center justify-between gap-2',
        children: [
          jsx('h3', { className: 'text-base font-semibold', children: t('peers') }),
          jsx(Button, {
            variant: 'secondary',
            size: 'sm',
            onClick: () => peersQuery.refetch(),
            disabled: peersQuery.isFetching,
            children: peersQuery.isFetching ? t('probing') : t('reprobe')
          })
        ]
      }),
      jsx('p', { className: 'text-xs', style: FAINT, children: t('selectPeerHint') }),
      peers.length
        ? jsx('div', {
          className: 'grid gap-2',
          style: { gridTemplateColumns: 'repeat(auto-fill, minmax(min(100%, 20rem), 1fr))' },
          children: peers.map(entry => jsx(PeerCard, {
            entry,
            probe: probeFor(entry.name),
            selected: entry.name === selectedPeer,
            onSelect: () => onSelectPeer(entry.name),
            t
          }, `peer-${text(entry.name)}`))
        })
        : jsx(EmptyState, { title: t('noPeers'), description: t('noPeersHint') }),
      jsx(Separator, {}),
      jsx('h3', { className: 'text-base font-semibold', children: t('localInbound') }),
      jsxs(Card, {
        children: [
          jsxs('div', {
            className: 'flex flex-wrap items-center gap-2 p-3 text-xs',
            children: [
              jsx(StatusDot, { tone: status?.adapter_connected ? 'good' : 'muted' }),
              status?.adapter_connected ? t('adapterConnected') : t('adapterOffline')
            ]
          }),
          jsxs('div', {
            className: 'grid gap-y-2 p-3 pt-0 text-xs',
            style: { columnGap: '1.5rem', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 14rem), 1fr))' },
            children: [
              Number.isFinite(Number(metrics.inbound_total)) && Number.isFinite(Number(metrics.outbound_total))
                ? jsxs('div', { children: [`${t('statusMetrics')}: `, t('metricsValue', Number(metrics.inbound_total) || 0, Number(metrics.outbound_total) || 0)] })
                : null,
              Number.isFinite(Number(consoleCounters.exchanges_in_memory))
                ? jsxs('div', { children: [`${t('consoleExchanges')}: `, text(consoleCounters.exchanges_in_memory)] })
                : null,
              Number.isFinite(Number(consoleCounters.traffic_records))
                ? jsxs('div', { children: [`${t('trafficRecords')}: `, text(consoleCounters.traffic_records)] })
                : null
            ].filter(Boolean)
          })
        ]
      })
    ]
  })
}

// --- conversations ----------------------------------------------------------------

function originBadge(item, t) {
  if (item.origin === 'panel') return t('originPanel')
  if (item.direction === 'inbound') return t('originInbound')
  return t('originAgent')
}

function ConversationList({ items, activeId, runningId, onSelect, t }) {
  if (!items.length) {
    return jsx(EmptyState, { title: t('noConversations'), description: t('noConversationsHint') })
  }
  return jsx(ScrollArea, {
    className: 'min-h-0',
    children: jsx('div', {
      // Inline-size containment keeps this box's min-content width out of the width
      // calculation of Radix ScrollArea's display:table viewport wrapper. The row
      // titles are `truncate` (single line), and min-w-0 on a flex item does not
      // change its contribution to an ancestor's min-content width, so the longest
      // title would otherwise stretch the wrapper past the viewport and clip every
      // row's right end (origin badge, message count, short id).
      // Inner padding keeps an outset running-arc ring clear of the scroll clipping.
      className: 'space-y-1 p-1',
      style: { contain: 'inline-size' },
      children: items.map(item => {
        const selected = item.context_id === activeId
        // The arc follows the backend's active_exchange_id (truth that survives a page
        // remount) or, for a backend without the field, the locally held unfinished
        // exchange belonging to this conversation.
        const running = Boolean(item.active_exchange_id) ||
          (Boolean(runningId) && item.context_id === runningId)
        return jsxs('button', {
          type: 'button',
          onClick: () => onSelect(item.context_id),
          className: cn(
            'relative w-full rounded-md px-2 py-1.5 text-left text-xs transition-colors duration-100 hover:transition-none',
            selected && 'bg-(--ui-row-active-background)'
          ),
          style: BORDER,
          children: [
            // Running exchange: the app's own global ring classes (see docs/architecture.md).
            running ? jsx('span', { 'aria-hidden': 'true', className: 'arc-border arc-row' }) : null,
            jsxs('div', {
              className: 'flex items-center justify-between gap-2',
              children: [
                jsx('span', { className: 'min-w-0 truncate font-medium', children: conversationTitle(item, t) }),
                jsxs(Fragment, {
                  children: [
                    titleIsCustom(item) ? jsx(Badge, { variant: 'outline', children: t('customTitleBadge') }) : null,
                    jsx(Badge, { variant: 'outline', children: originBadge(item, t) })
                  ]
                })
              ]
            }),
            jsxs('div', {
              className: 'mt-0.5 flex items-center justify-between gap-2',
              style: FAINT,
              children: [
                jsx('span', { className: 'min-w-0 truncate', children: text(item.peer) }),
                jsx('span', { className: 'shrink-0', children: t('messagesCount', Number(item.message_count) || 0) })
              ]
            }),
            jsxs('div', {
              className: 'flex items-center justify-between gap-2',
              style: FAINT,
              children: [
                jsx('span', { className: 'min-w-0 truncate', children: formatTs(item.last_ts) }),
                jsx('span', {
                  className: 'shrink-0 font-mono',
                  title: text(item.context_id),
                  children: shortContextId(item.context_id)
                })
              ]
            })
          ]
        }, `conv-${text(item.context_id)}`)
      })
    })
  })
}

// Rename dialog: same Dialog vocabulary as the card tab's discover dialog. Enter
// saves, Escape cancels (Radix owns Escape via onOpenChange); while a save or a
// restore is pending every control is disabled. Failures keep the dialog open and
// render the backend's reason inline — the same border-box error style as ErrorLines.
// The stored value may differ from the input (trim + credential masking), so the
// response's `name` is the truth the caller refetches with.
function RenameDialog({ open, onOpenChange, api, contextId, currentTitle, custom, onSaved, t }) {
  const [name, setName] = useState(currentTitle)
  // Reseed the field from the row's current title each time the dialog opens.
  useEffect(() => {
    if (open) setName(currentTitle)
  }, [open, currentTitle])
  const saveMutation = useMutation({
    mutationFn: value => api.setConversationName(contextId, value),
    onSuccess: () => {
      onOpenChange(false)
      onSaved()
    },
    onError: () => {}
  })
  const restoreMutation = useMutation({
    mutationFn: () => api.clearConversationName(contextId),
    onSuccess: () => {
      onOpenChange(false)
      onSaved()
    },
    onError: () => {}
  })
  const pending = saveMutation.isPending || restoreMutation.isPending
  const restorePending = restoreMutation.isPending
  const errorPayload = saveMutation.error
    ? { reason: restErrorDetail(saveMutation.error, ['detail', 'reason']) }
    : restoreMutation.error
      ? { reason: restErrorDetail(restoreMutation.error, ['reason']) }
      : null
  const errorTitle = restoreMutation.error ? t('restoreFailed') : t('renameFailed')
  const save = () => {
    if (pending || !name.trim()) return
    saveMutation.mutate(name)
  }
  return jsxs(Dialog, {
    open,
    onOpenChange,
    children: [
      // Radix renders the content only while open; mirror that here so the closed
      // dialog's controls (its Cancel button included) never leak into other views.
      open ? jsx(DialogContent, {
        className: 'max-w-md',
        children: jsxs('div', {
          'data-a2a-rename': 'dialog',
          className: 'space-y-3',
          onKeyDown: event => {
            if (isSubmitEnter(event)) {
              event.preventDefault()
              save()
            }
          },
          children: [
            jsxs(DialogHeader, {
              children: [
                jsx(DialogTitle, { children: t('renameTitle') }),
                jsx(DialogDescription, { children: t('renameHint') })
              ]
            }),
            jsx(Field, {
              label: t('nameLabel'),
              children: jsx(Input, {
                value: name,
                onChange: event => setName(event.target.value),
                maxLength: 80,
                disabled: pending,
                autoFocus: true,
                placeholder: t('nameLabel')
              })
            }),
            errorPayload ? jsx(ErrorLines, { payload: errorPayload, title: errorTitle, t }) : null,
            jsxs('div', {
              className: 'flex flex-wrap items-center justify-end gap-2',
              children: [
                custom
                  ? jsx(Button, {
                    variant: 'secondary',
                    size: 'sm',
                    onClick: () => restoreMutation.mutate(),
                    disabled: pending,
                    children: restorePending ? t('working') : t('restoreAutoTitle')
                  })
                  : null,
                jsx(Button, {
                  variant: 'secondary',
                  size: 'sm',
                  onClick: () => onOpenChange(false),
                  disabled: pending,
                  children: t('cancel')
                }),
                jsx(Button, {
                  size: 'sm',
                  onClick: save,
                  disabled: pending || !name.trim(),
                  children: saveMutation.isPending ? t('working') : t('save')
                })
              ]
            })
          ]
        })
      }) : null
    ]
  })
}

// The thread's title bar: the row's title, the full context id with the raw-JSON
// copy affordance, and the Rename entry. Only rendered while a conversation is
// selected; explains itself when the names store is degraded (rename disabled).
function ConversationHeader({ item, names, onRename, t }) {
  // Only an explicit `available: false` from the backend disables renaming: an
  // undefined `names` just means the list has not answered yet.
  const namesAvailable = !(names && names.available === false)
  const namesReason = names && typeof names.reason === 'string' ? names.reason : ''
  return jsxs('div', {
    className: 'flex flex-wrap items-center justify-between gap-2',
    'data-a2a-thread-header': 'true',
    children: [
      jsxs('div', {
        className: 'flex min-w-0 flex-wrap items-center gap-2',
        children: [
          jsx('span', { className: 'min-w-0 truncate text-sm font-medium', children: conversationTitle(item, t) }),
          titleIsCustom(item) ? jsx(Badge, { variant: 'outline', children: t('customTitleBadge') }) : null,
          jsx('span', {
            className: 'inline-flex items-center gap-1 font-mono text-xs',
            style: FAINT,
            children: [
              jsx('span', { className: 'break-all', children: text(item.context_id) }),
              jsx(CopyButton, {
                text: text(item.context_id),
                buttonSize: 'xs',
                showLabel: false,
                preventDefault: true,
                stopPropagation: true
              })
            ]
          })
        ]
      }),
      jsxs('div', {
        className: 'flex items-center gap-2',
        children: [
          !namesAvailable
            ? jsx('span', { className: 'text-xs', style: MUTED, children: t('namesUnavailable', namesReason) })
            : null,
          jsx(Button, {
            variant: 'secondary',
            size: 'sm',
            onClick: onRename,
            disabled: !namesAvailable,
            children: t('rename')
          })
        ]
      })
    ]
  })
}

function ExchangeView({ view, hidePayload, t }) {
  if (!view) return null
  const failed = view.state === 'failed'
  const canceled = view.state === 'canceled'
  const inputRequired = view.state === 'input-required'
  const progress = list(view.progress)
  // Payload (reply + artifact boxes) hides once the exchange is terminal AND the thread
  // already carries the same text as the agent message — the panel would show it twice.
  // Everything else (failure detail, notices, progress) stays while the exchange is selected.
  const payload = hidePayload ? null : jsxs(Fragment, {
    children: [
      view.reply
        ? jsx('div', {
          className: 'whitespace-pre-wrap break-words rounded-md border p-2 text-sm',
          style: BORDER,
          children: text(view.reply)
        })
        : null,
      list(view.artifacts).length
        ? jsx('div', {
          className: 'space-y-1',
          children: list(view.artifacts).map((artifact, index) => jsx('div', {
            className: 'whitespace-pre-wrap break-words rounded-md border p-2 text-sm',
            style: BORDER,
            children: text(artifact)
          }, `artifact-${index}`))
        })
        : null
    ]
  })
  return jsxs('div', {
    className: 'space-y-2',
    'data-a2a-exchange': text(view.state),
    children: [
      failed
        ? jsx(ErrorLines, { payload: view, title: t('exchangeFailed'), t })
        : null,
      canceled ? jsx('div', { className: 'text-xs', style: MUTED, children: t('exchangeCanceled') }) : null,
      inputRequired ? jsx('div', { className: 'rounded-md border p-2 text-xs', style: BORDER, children: t('inputRequired') }) : null,
      jsx(WarningNotice, { warning: view.warning, t }),
      payload,
      progress.length
        ? jsxs('details', {
          children: [
            jsx('summary', { className: 'cursor-pointer text-xs font-medium', style: MUTED, children: t('progressLabel') }),
            jsx('div', {
              className: 'mt-1 space-y-1',
              children: progress.map(entry => jsxs('div', {
                className: 'text-xs',
                style: FAINT,
                children: [`[${text(entry.kind)}/${text(entry.state)}] `, text(entry.text)]
              }, `progress-${text(entry.seq)}`))
            })
          ]
        })
        : null
    ]
  })
}

function ConversationsTab({ api, selectedPeer, narrow, t, notify }) {
  const listQuery = useQuery({ queryKey: [PLUGIN_ID, 'conversations'], queryFn: () => api.conversations() })
  const items = list(listQuery.data?.conversations)
  const [activeId, setActiveId] = useState('')
  const threadQuery = useQuery({
    queryKey: [PLUGIN_ID, 'conversation', activeId],
    queryFn: () => api.conversation(activeId, 200),
    enabled: Boolean(activeId)
  })
  const [exchangeId, setExchangeId] = useState('')
  // Adoption bookkeeping: "New conversation" suppresses auto-adoption for the rest of
  // this mount; dead ids are 404'd exchange ids a stale list must not re-adopt.
  const [suppressAutoAdopt, setSuppressAutoAdopt] = useState(false)
  const [deadExchanges, setDeadExchanges] = useState(() => new Set())
  // The conversation the held exchange was started from (send success or adoption).
  // It drives the single terminal follow below and is cleared together with the
  // exchange (404 / "New conversation").
  const [originContextId, setOriginContextId] = useState('')
  // Signature "exchangeId:state" of the terminal transition already handled: the
  // refetch-once + follow-once logic below must not rerun when the selection changes.
  const [handledTerminal, setHandledTerminal] = useState('')
  const exchangeQuery = useQuery({
    queryKey: [PLUGIN_ID, 'exchange', exchangeId],
    queryFn: () => api.exchange(exchangeId),
    enabled: Boolean(exchangeId),
    refetchInterval: query => {
      const view = query.state.data
      return view && !TERMINAL_EXCHANGE_STATES.includes(view.state) ? EXCHANGE_POLL_MS : false
    }
  })
  const view = exchangeQuery.data
  const running = Boolean(view) && !TERMINAL_EXCHANGE_STATES.includes(view.state)
  // The session whose row wears the running arc: the selected exchange is unfinished and
  // belongs to that conversation.
  const runningId = running && view.context_id ? text(view.context_id) : ''
  const [draft, setDraft] = useState('')
  const [renameOpen, setRenameOpen] = useState(false)
  const sendMutation = useMutation({
    mutationFn: payload => api.call(payload.peer, payload.message, payload.context_id),
    onSuccess: started => {
      setExchangeId(started.exchange_id)
      if (started.context_id) setOriginContextId(started.context_id)
      if (started.context_id && !activeId) setActiveId(started.context_id)
      queryClient.invalidateQueries({ queryKey: [PLUGIN_ID, 'conversations'] })
      // The worker persists the question right after /call returns — refetch the thread.
      if (started.context_id) {
        queryClient.invalidateQueries({ queryKey: [PLUGIN_ID, 'conversation', started.context_id] })
      }
    },
    onError: error => notify(error, t('notifyCallFailed'))
  })
  const cancelMutation = useMutation({
    mutationFn: () => api.cancelExchange(exchangeId),
    onError: error => notify(error, t('notifyCancelFailed'))
  })

  // Row click: move the selection, and when nothing is running locally adopt the row's
  // in-flight exchange (the user aimed at a conversation whose call is still going).
  const selectConversation = contextId => {
    setActiveId(contextId)
    if (running) return
    const item = items.find(entry => entry.context_id === contextId)
    const adopt = item ? text(item.active_exchange_id) : ''
    if (adopt && !deadExchanges.has(adopt) && adopt !== exchangeId) {
      setExchangeId(adopt)
      setOriginContextId(contextId)
    }
  }

  // Terminal handling fires exactly once per (exchange, state): refetch the list and
  // the exchange's conversation, and follow the peer's final context a single time —
  // only when it differs from the initiating conversation and the user is still
  // waiting there. Selection otherwise belongs to the user, so this effect must never
  // move it back on later clicks (the handledTerminal guard keeps both the
  // invalidations and the follow from rerunning while the selection changes).
  useEffect(() => {
    if (!exchangeId || !view || !TERMINAL_EXCHANGE_STATES.includes(view.state)) return
    const signature = `${exchangeId}:${view.state}`
    if (handledTerminal === signature) return
    setHandledTerminal(signature)
    queryClient.invalidateQueries({ queryKey: [PLUGIN_ID, 'conversations'] })
    if (view.context_id) {
      queryClient.invalidateQueries({ queryKey: [PLUGIN_ID, 'conversation', view.context_id] })
    }
    if (view.context_id && originContextId &&
        view.context_id !== originContextId && activeId === originContextId) {
      setActiveId(view.context_id)
      // The exchange now lives on the final conversation; retag the origin so the
      // same exchange can never follow a second time.
      setOriginContextId(view.context_id)
    }
  }, [view, exchangeId, handledTerminal, originContextId, activeId])

  // The page component unmounts on navigation, so exchange state is component memory.
  // On mount and on every list refresh, adopt the newest conversation that carries a
  // live active_exchange_id (backend truth) unless one is already held, it is known
  // dead, or the user started a new conversation this mount.
  useEffect(() => {
    if (exchangeId || suppressAutoAdopt) return
    const item = items.find(entry => {
      const id = text(entry.active_exchange_id)
      return id && !deadExchanges.has(id)
    })
    if (!item) return
    setExchangeId(text(item.active_exchange_id))
    setOriginContextId(text(item.context_id))
    if (!activeId) setActiveId(item.context_id)
  }, [items, exchangeId, activeId, suppressAutoAdopt, deadExchanges])

  // A 404 for GET /exchanges/{id} (record gone, e.g. after a gateway restart) is not a
  // user-facing error: drop the dead id silently and remember it so a stale list cannot
  // re-adopt it into a refetch loop.
  useEffect(() => {
    if (!exchangeId || !isNotFound(exchangeQuery.error)) return
    setDeadExchanges(current => new Set(current).add(exchangeId))
    setExchangeId('')
    setOriginContextId('')
  }, [exchangeQuery.error, exchangeId])

  const meta = items.find(item => item.context_id === activeId)
  const inboundConversation = Boolean(meta && meta.direction === 'inbound' && meta.origin !== 'panel')
  const messages = list(threadQuery.data?.messages)
  // Hide the exchange payload only when the exchange is terminal and the persisted
  // thread already shows the same answer as an agent message; otherwise (running,
  // failed, persistence gap) keep it.
  const threadHasReply = Boolean(view && view.reply &&
    TERMINAL_EXCHANGE_STATES.includes(view.state) &&
    messages.some(entry => entry.role === 'agent' && entry.text === view.reply))

  // The exchange panel (progress + payload, working hint, cancel) belongs to the
  // exchange's own conversation: it renders only while the selected conversation is
  // the exchange's context — or the initiating one while the view has not loaded yet.
  // On any other row only the list's running arc keeps marking the exchange.
  const exchangeContextId = view && view.context_id ? text(view.context_id) : ''
  const exchangePanelVisible = Boolean(exchangeId) &&
    (exchangeContextId ? activeId === exchangeContextId : activeId === originContextId)

  const send = () => {
    const value = draft.trim()
    if (!value || sendMutation.isPending || running) return
    if (!activeId && !selectedPeer) return
    sendMutation.mutate({ peer: selectedPeer, message: value, context_id: activeId })
    setDraft('')
  }

  // A successful rename/restore has changed the backend's names file: the list (and
  // through its refetch the row's title, badge and header) must be pulled again.
  const refetchListAfterRename = () => {
    queryClient.invalidateQueries({ queryKey: [PLUGIN_ID, 'conversations'] })
  }

  return jsxs('div', {
    className: 'flex flex-col gap-3',
    'data-a2a-conversations': 'tab',
    children: [
      jsx('div', {
        className: 'flex items-center justify-between gap-2',
        children: [
          jsx('h3', { className: 'text-base font-semibold', children: t('conversations') }),
          jsx(Button, {
            variant: 'secondary',
            size: 'sm',
            onClick: () => {
              setActiveId('')
              setExchangeId('')
              setOriginContextId('')
              // No auto-adoption for the rest of this mount: the user chose a blank
              // slate. Clicking a conversation row still adopts (see selectConversation).
              setSuppressAutoAdopt(true)
            },
            children: t('newConversation')
          })
        ]
      }),
      jsxs('div', {
        className: narrow ? 'flex flex-col gap-3' : 'grid gap-3',
        style: narrow ? undefined : { gridTemplateColumns: 'minmax(13rem, 16rem) minmax(0, 1fr)' },
        children: [
          jsx('div', {
            className: 'min-h-0',
            children: listQuery.isLoading
              ? jsx(PageSkeleton, {})
              : jsx(ConversationList, { items, activeId, runningId, onSelect: selectConversation, t })
          }),
          jsxs('div', {
            className: 'flex min-h-0 flex-col gap-2',
            children: [
              activeId
                ? jsxs(Fragment, {
                  children: [
                    jsx(ConversationHeader, {
                      // A conversation started this mount is selected before the list
                      // refetch brings its row back: stand the id in for the missing row,
                      // with an explicit null title (not a missing field, which would
                      // read as an older backend).
                      item: meta || { context_id: activeId, title: null, title_source: null },
                      names: listQuery.data?.names,
                      onRename: () => setRenameOpen(true),
                      t
                    }),
                    jsx(RenameDialog, {
                      open: renameOpen,
                      onOpenChange: setRenameOpen,
                      api,
                      contextId: activeId,
                      currentTitle: meta && typeof meta.title === 'string' && meta.title ? meta.title : '',
                      custom: titleIsCustom(meta),
                      onSaved: refetchListAfterRename,
                      t
                    })
                  ]
                })
                : null,
              !activeId && !exchangeId ? jsx('div', { className: 'text-xs', style: FAINT, children: t('threadEmpty') }) : null,
              activeId && !threadQuery.isLoading
                ? messages.length
                  ? jsx(ScrollArea, {
                    className: 'min-h-0',
                    children: jsx('div', {
                      className: 'space-y-2',
                      children: messages.map((entry, index) => jsxs('div', {
                        className: 'rounded-md border p-2 text-sm',
                        style: BORDER,
                        children: [
                          jsx('div', { className: 'text-xs font-medium', style: MUTED, children: text(entry.role) }),
                          jsx('div', { className: 'mt-1 whitespace-pre-wrap break-words', children: text(entry.text) })
                        ]
                      }, `msg-${index}`))
                    })
                  })
                  : jsx('div', { className: 'text-xs', style: FAINT, children: t('threadEmpty') })
                : null,
              exchangePanelVisible ? jsx(ExchangeView, { view, hidePayload: threadHasReply, t }) : null,
              running && exchangePanelVisible
                ? jsxs('div', {
                  className: 'flex items-center gap-2 text-xs',
                  style: MUTED,
                  children: [
                    t('working'),
                    jsx(Button, {
                      variant: 'outline',
                      size: 'xs',
                      onClick: () => cancelMutation.mutate(),
                      disabled: cancelMutation.isPending,
                      children: t('cancel')
                    })
                  ]
                })
                : null,
              inboundConversation ? jsx('div', { className: 'rounded-md border p-2 text-xs', style: BORDER, children: t('inboundWarning') }) : null,
              jsxs('div', {
                className: 'space-y-1',
                children: [
                  jsx(Textarea, {
                    value: draft,
                    onChange: event => setDraft(event.target.value),
                    placeholder: t('inputPlaceholder'),
                    onKeyDown: event => {
                      if (isSubmitEnter(event)) {
                        event.preventDefault()
                        send()
                      }
                    }
                  }),
                  jsxs('div', {
                    className: 'flex flex-wrap items-center justify-between gap-2 text-xs',
                    style: FAINT,
                    children: [
                      activeId || selectedPeer ? t('sendHint') : t('conversationPeerMissing'),
                      jsx(Button, {
                        size: 'sm',
                        onClick: send,
                        disabled: !draft.trim() || sendMutation.isPending || running || (!activeId && !selectedPeer),
                        children: sendMutation.isPending ? t('working') : t('send')
                      })
                    ]
                  })
                ]
              })
            ]
          })
        ]
      })
    ]
  })
}

// --- tasks ------------------------------------------------------------------------

function TaskRow({ task, peerName, t }) {
  const status = task.status && typeof task.status === 'object' ? task.status : {}
  return jsxs('div', {
    className: 'rounded-md border p-2 text-xs',
    style: BORDER,
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center gap-2',
        children: [
          jsx('span', { className: 'font-mono', children: text(task.id) }),
          jsx(Badge, { variant: 'outline', children: text(status.state) }),
          peerName ? jsx(Badge, { variant: 'muted', children: text(peerName) }) : null
        ]
      }),
      jsxs('div', {
        className: 'mt-1 flex flex-wrap gap-2',
        style: FAINT,
        children: [
          text(status.timestamp) ? jsx('span', { children: formatTs(status.timestamp) }) : null,
          text(task.reply) ? jsx('span', { className: 'min-w-0 truncate', children: text(task.reply) }) : null
        ]
      }),
      jsx('div', { className: 'mt-1', children: jsx(CollapsibleJson, { label: t('rawJson'), value: task }) })
    ]
  }, `task-${text(task.id)}`)
}

function TasksTab({ api, selectedPeer, t, notify }) {
  const [showPeer, setShowPeer] = useState(false)
  const peerQuery = useQuery({
    queryKey: [PLUGIN_ID, 'tasks', 'peer', selectedPeer],
    queryFn: () => api.tasks(selectedPeer),
    enabled: showPeer && Boolean(selectedPeer)
  })
  const cardQuery = useQuery({
    queryKey: [PLUGIN_ID, 'peer-card', selectedPeer],
    queryFn: () => api.peerCard(selectedPeer),
    enabled: Boolean(selectedPeer),
    staleTime: 15_000
  })
  const card = cardQuery.data
  const peerSupportsListing = Boolean(
    card && card.reachable && card.card &&
    list(card.card.supportedInterfaces).some(iface => iface && iface.protocolBinding === 'JSONRPC')
  )

  return jsxs('div', {
    className: 'space-y-3',
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center justify-between gap-2',
        children: [
          jsx('h3', {
            className: 'text-base font-semibold',
            children: showPeer ? t('peerTasks') : t('localTasks')
          }),
          peerSupportsListing
            ? jsx(Button, {
              variant: 'secondary',
              size: 'sm',
              onClick: () => setShowPeer(current => !current),
              children: showPeer ? t('showLocalTasks') : t('peerTasks')
            })
            : null
        ]
      }),
      showPeer && !peerSupportsListing ? jsx('div', { className: 'text-xs', style: FAINT, children: t('peerTasksUnsupported') }) : null,
      showPeer
        ? peerQuery.isLoading
          ? jsx(PageSkeleton, {})
          : peerQuery.error
            ? jsx(ErrorState, { title: t('peerTasksFailed'), description: messageFor(peerQuery.error) })
            : peerQuery.data && peerQuery.data.supported === false
              ? jsx('div', { className: 'text-xs', style: FAINT, children: text(peerQuery.data.reason) || t('peerTasksUnsupported') })
              : peerQuery.data && peerQuery.data.ok
                ? jsx('div', {
                  className: 'space-y-2',
                  children: [
                    jsx(WarningNotice, { warning: peerQuery.data.warning, t }),
                    ...list(peerQuery.data.result?.tasks).map(task => jsx(TaskRow, { task, t }, `peer-${text(task.id)}`))
                  ]
                })
                : peerQuery.data
                  ? jsx(ErrorLines, { payload: peerQuery.data, title: t('peerTasksFailed'), t })
                  : null
        : jsx(LocalTasksUnavailable, { t })
    ]
  })
}

function LocalTasksUnavailable({ t }) {
  return jsxs('div', {
    className: 'rounded-md border p-3 text-xs',
    style: BORDER,
    children: [
      jsx('div', { className: 'font-medium', children: t('localTasksUnavailable') }),
      jsx('div', { className: 'mt-1', style: FAINT, children: text(t('localTasksReason')) })
    ]
  })
}

// --- agent card ---------------------------------------------------------------------

function FindingList({ findings, t }) {
  const rows = list(findings)
  if (!rows.length) {
    return jsx('div', { className: 'text-xs', style: FAINT, children: t('noFindings') })
  }
  return jsx('div', {
    className: 'space-y-1',
    children: rows.map((finding, index) => jsxs('div', {
      className: 'flex flex-wrap items-center gap-2 text-xs',
      children: [
        jsx(Badge, {
          variant: finding.severity === 'error' ? 'destructive' : 'warn',
          children: finding.severity === 'error' ? t('severityError') : t('severityWarning')
        }),
        jsx('span', { children: text(finding.message) })
      ]
    }, `finding-${index}`))
  })
}

function CardSummary({ summary, card, t }) {
  const interfaces = list(summary.interfaces)
  const skills = list(summary.skills)
  const caps = []
  if (summary.streaming) caps.push(t('streamingCap'))
  if (summary.push_notifications) caps.push(t('pushCap'))
  return jsxs(Card, {
    children: jsx('div', {
      className: 'space-y-3 p-3 text-sm',
      children: [
        summary.name ? jsxs('div', { children: [`${t('cardName')}: `, text(summary.name)] }) : null,
        summary.description
          ? jsxs('div', { className: 'break-words', style: MUTED, children: [`${t('cardDescription')}: `, text(summary.description)] })
          : null,
        summary.rpc_url ? jsxs('div', { className: 'break-all font-mono text-xs', children: [`${t('cardAddress')}: `, text(summary.rpc_url)] }) : null,
        summary.protocol_version ? jsxs('div', { children: [`${t('cardProtocol')}: `, text(summary.protocol_version)] }) : null,
        interfaces.length
          ? jsxs('div', {
            children: [
              `${t('cardInterfaces')}: `,
              jsx('div', {
                className: 'mt-1 space-y-1',
                children: interfaces.map((iface, index) => jsxs('div', {
                  className: 'text-xs',
                  style: MUTED,
                  children: [`${text(iface.protocol_binding)} (${t('bindingLabel')}) · ${text(iface.url)} · ${text(iface.protocol_version)}`]
                }, `iface-${index}`))
              })
            ]
          })
          : null,
        caps.length
          ? jsxs('div', {
            className: 'flex flex-wrap items-center gap-1.5',
            children: [
              jsx('span', { className: 'text-xs', style: MUTED, children: t('cardCapabilities') }),
              caps.map(cap => jsx(Badge, { variant: 'outline', children: cap }, `cap-${cap}`))
            ]
          })
          : null,
        jsxs('div', {
          className: 'flex flex-wrap items-center gap-1.5',
          children: [
            jsx('span', { className: 'text-xs', style: MUTED, children: t('cardAuth') }),
            jsx(Badge, {
              variant: summary.auth_declared ? 'warn' : 'outline',
              children: summary.auth_declared ? t('authDeclared') : t('authNone')
            })
          ]
        }),
        skills.length
          ? jsxs('div', {
            children: [
              jsxs('div', {
                className: 'flex flex-wrap items-center gap-1.5',
                children: [
                  `${t('cardSkills')}: `,
                  jsx(Badge, { variant: 'muted', children: text(summary.skill_count) })
                ]
              }),
              jsx('div', {
                className: 'mt-1 flex flex-wrap gap-1.5',
                children: skills.slice(0, 20).map((skill, index) => jsx(Badge, { variant: 'outline', children: text(skill) }, `skill-${index}`))
              })
            ]
          })
          : null,
        card ? jsx('div', { className: 'pt-1', children: jsx(CollapsibleJson, { label: t('rawJson'), value: card }) }) : null
      ].filter(Boolean)
    })
  })
}

function DiscoverDialog({ api, t, notify }) {
  const [open, setOpen] = useState(false)
  const [url, setUrl] = useState('')
  const discover = useMutation({
    mutationFn: value => api.discover(value),
    onError: error => notify(error, t('notifyDiscoverFailed'))
  })
  const result = discover.data
  return jsxs(Dialog, {
    open,
    onOpenChange: setOpen,
    children: [
      jsx(Button, { variant: 'secondary', size: 'sm', onClick: () => setOpen(true), children: t('discoverTitle') }),
      jsx(DialogContent, {
        className: 'max-w-2xl',
        children: jsxs('div', {
          className: 'space-y-3',
          children: [
            jsxs(DialogHeader, {
              children: [
                jsx(DialogTitle, { children: t('discoverTitle') }),
                jsx(DialogDescription, { children: t('discoverHint') })
              ]
            }),
            jsxs('div', {
              className: 'flex flex-wrap items-end gap-2',
              children: [
                jsx(Field, {
                  label: t('discoverUrlLabel'),
                  children: jsx(Input, {
                    value: url,
                    onChange: event => setUrl(event.target.value),
                    placeholder: t('discoverUrlLabel')
                  })
                }),
                jsx(Button, {
                  onClick: () => discover.mutate(url.trim()),
                  disabled: !url.trim() || discover.isPending,
                  children: discover.isPending ? t('probing') : t('discoverRun')
                })
              ]
            }),
            discover.isPending ? jsx(PageSkeleton, {}) : null,
            result
              ? jsxs(Fragment, {
                children: [
                  jsx(CardSummary, { summary: result.summary || { available: false }, card: result.card, t }),
                  jsx('div', { className: 'text-xs', style: MUTED, children: jsx(FindingList, { findings: result.findings, t }) })
                ]
              })
              : null
          ]
        })
      })
    ]
  })
}

function CardTab({ api, selectedPeer, t, notify }) {
  const cardQuery = useQuery({
    queryKey: [PLUGIN_ID, 'peer-card', selectedPeer],
    queryFn: () => api.peerCard(selectedPeer),
    enabled: Boolean(selectedPeer),
    staleTime: 15_000
  })
  const data = cardQuery.data
  return jsxs('div', {
    className: 'space-y-3',
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center justify-between gap-2',
        children: [
          jsx('h3', { className: 'text-base font-semibold', children: t('agentCard') }),
          jsx(DiscoverDialog, { api, t, notify })
        ]
      }),
      !selectedPeer ? jsx(EmptyState, { title: t('cardNoPeer') }) : null,
      selectedPeer && cardQuery.isLoading ? jsx(PageSkeleton, {}) : null,
      selectedPeer && cardQuery.error
        ? jsx(ErrorState, { title: t('cardLoadFailed'), description: messageFor(cardQuery.error) })
        : null,
      selectedPeer && data && data.reachable === false
        ? jsx(ErrorLines, { payload: data, title: t('cardLoadFailed'), t })
        : null,
      selectedPeer && data && data.reachable
        ? jsxs('div', {
          className: 'space-y-2',
          children: [
            jsx(CardSummary, { summary: data.summary, card: data.card, t }),
            jsxs(Card, {
              children: jsxs('div', {
                className: 'space-y-2 p-3',
                children: [
                  jsx('h4', { className: 'text-sm font-semibold', children: t('findings') }),
                  jsx(FindingList, { findings: data.findings, t })
                ]
              })
            })
          ]
        })
        : null
    ]
  })
}

// --- traffic -------------------------------------------------------------------------

function TrafficRecord({ record, t }) {
  return jsxs('div', {
    className: 'rounded-md border p-2 text-xs',
    style: BORDER,
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center gap-2',
        children: [
          jsx('span', { style: FAINT, children: formatTs(record.ts) }),
          jsx('span', { className: 'font-medium', children: text(record.target) }),
          jsx(Badge, { variant: 'outline', children: text(record.method) }),
          jsx(Badge, {
            variant: record.http_status && Number(record.http_status) < 400 ? 'muted' : 'destructive',
            children: text(record.http_status)
          }),
          jsx('span', { style: FAINT, children: `${text(record.latency_ms)}ms` })
        ]
      }),
      isRedirectPayload(record)
        ? jsx('div', {
          className: 'mt-1',
          style: MUTED,
          children: t('redirected', record.redirect.status ?? '', text(record.redirect.location_host))
        })
        : null,
      jsxs('div', {
        className: 'mt-1 grid gap-2',
        style: { gridTemplateColumns: 'minmax(0, 1fr)' },
        children: [
          jsx(CollapsibleJson, { label: t('requestJson'), value: record.request }),
          jsx(CollapsibleJson, { label: t('responseJson'), value: record.response })
        ]
      })
    ]
  }, `traffic-${text(record.ts)}-${text(record.method)}`)
}

function TrafficTab({ api, peers, t, notify }) {
  const trafficQuery = useQuery({ queryKey: [PLUGIN_ID, 'traffic'], queryFn: () => api.traffic(200) })
  const clearMutation = useMutation({
    mutationFn: () => api.clearTraffic(),
    onSuccess: () => trafficQuery.refetch(),
    onError: error => notify(error, t('notifyClearFailed'))
  })
  const rpcMutation = useMutation({
    mutationFn: payload => api.rpc(payload),
    onSuccess: () => trafficQuery.refetch(),
    onError: error => notify(error, t('notifyRpcFailed'))
  })
  const records = list(trafficQuery.data?.records)
  const [target, setTarget] = useState('')
  const [manualUrl, setManualUrl] = useState('')
  const [method, setMethod] = useState(RPC_METHODS[0])
  const [params, setParams] = useState('{}')
  const peerOptions = [
    ...peers.map(name => ({ value: `peer:${name}`, label: name })),
    { value: 'manual', label: t('manualTarget') }
  ]
  const selectedOption = target || (peers.length ? `peer:${peers[0]}` : 'manual')
  const send = () => {
    let parsed = {}
    try {
      parsed = JSON.parse(params || '{}')
    } catch (_) {
      notify(new Error(t('invalidParams')), t('invalidParams'))
      return
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      notify(new Error(t('invalidParams')), t('invalidParams'))
      return
    }
    if (selectedOption === 'manual') {
      const url = manualUrl.trim()
      if (!url) return
      rpcMutation.mutate({ url, method, params: parsed })
      return
    }
    const peerName = selectedOption.startsWith('peer:') ? selectedOption.slice(5) : ''
    if (!peerName) return
    rpcMutation.mutate({ peer: peerName, method, params: parsed })
  }

  return jsxs('div', {
    className: 'space-y-3',
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center justify-between gap-2',
        children: [
          jsx('h3', { className: 'text-base font-semibold', children: t('traffic') }),
          jsx(Button, {
            variant: 'secondary',
            size: 'sm',
            onClick: () => clearMutation.mutate(),
            disabled: clearMutation.isPending || !records.length,
            children: t('clearTraffic')
          })
        ]
      }),
      trafficQuery.isLoading
        ? jsx(PageSkeleton, {})
        : records.length
          ? jsx('div', {
            className: 'space-y-2',
            children: records.slice().reverse().map(record => jsx(TrafficRecord, { record, t }, `traffic-${text(record.ts)}-${text(record.method)}`))
          })
          : jsx(EmptyState, { title: t('trafficEmpty') }),
      jsx(Separator, {}),
      jsxs(Card, {
        children: jsxs('div', {
          className: 'space-y-3 p-3',
          children: [
            jsx('h4', { className: 'text-sm font-semibold', children: t('rawRequest') }),
            jsx('p', { className: 'text-xs', style: FAINT, children: t('rawRequestHint') }),
            jsxs('div', {
              className: 'flex flex-wrap items-end gap-2',
              children: [
                jsx(Field, {
                  label: t('targetLabel'),
                  children: jsx(SelectBox, {
                    value: selectedOption,
                    onValueChange: setTarget,
                    placeholder: t('targetLabel'),
                    options: peerOptions
                  })
                }),
                selectedOption === 'manual'
                  ? jsx(Field, {
                    label: t('discoverUrlLabel'),
                    children: jsx(Input, {
                      value: manualUrl,
                      onChange: event => setManualUrl(event.target.value),
                      placeholder: t('discoverUrlLabel')
                    })
                  })
                  : null,
                jsx(Field, {
                  label: t('methodLabel'),
                  children: jsx(SelectBox, {
                    value: method,
                    onValueChange: setMethod,
                    placeholder: t('methodLabel'),
                    options: RPC_METHODS.map(name => ({ value: name, label: name }))
                  })
                })
              ]
            }),
            jsx(Field, {
              label: t('paramsLabel'),
              children: jsx(Textarea, {
                value: params,
                onChange: event => setParams(event.target.value)
              })
            }),
            jsx('div', {
              children: jsx(Button, {
                onClick: send,
                disabled: rpcMutation.isPending || (selectedOption === 'manual' && !manualUrl.trim()),
                children: rpcMutation.isPending ? t('working') : t('sendRequest')
              })
            })
          ]
        })
      })
    ]
  })
}

// --- audit ----------------------------------------------------------------------------

function AuditTab({ api, t }) {
  const [direction, setDirection] = useState('all')
  const [peer, setPeer] = useState('')
  const auditQuery = useQuery({
    queryKey: [PLUGIN_ID, 'audit', direction, peer],
    queryFn: () => api.audit({ direction: direction === 'all' ? '' : direction, peer }),
    staleTime: 0
  })
  const records = list(auditQuery.data?.records)
  return jsxs('div', {
    className: 'space-y-3',
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center justify-between gap-2',
        children: [
          jsx('h3', { className: 'text-base font-semibold', children: t('audit') }),
          jsxs('div', {
            className: 'flex flex-wrap items-end gap-2',
            children: [
              jsx(Field, {
                label: t('directionLabel'),
                children: jsx(SelectBox, {
                  value: direction,
                  onValueChange: setDirection,
                  placeholder: t('allDirections'),
                  options: [
                    { value: 'all', label: t('allDirections') },
                    { value: 'inbound', label: t('inboundDirection') },
                    { value: 'outbound', label: t('outboundDirection') }
                  ]
                })
              }),
              jsx(Field, {
                label: t('peerFilter'),
                children: jsx(Input, {
                  value: peer,
                  onChange: event => setPeer(event.target.value),
                  placeholder: t('peerFilterPlaceholder')
                })
              }),
              jsx(Button, {
                variant: 'secondary',
                size: 'sm',
                onClick: () => auditQuery.refetch(),
                disabled: auditQuery.isFetching,
                children: t('refresh')
              })
            ]
          })
        ]
      }),
      auditQuery.isLoading
        ? jsx(PageSkeleton, {})
        : records.length
          ? jsx('div', {
            className: 'space-y-1',
            children: records.map((record, index) => jsxs('div', {
              className: 'rounded-md border px-2 py-1.5 text-xs',
              style: BORDER,
              children: [
                jsxs('div', {
                  className: 'flex flex-wrap items-center gap-2',
                  children: [
                    jsx('span', { style: FAINT, children: formatTs(record.ts) }),
                    jsx(Badge, { variant: 'outline', children: text(record.direction) }),
                    jsx('span', { className: 'font-medium', children: text(record.peer) }),
                    record.task_id ? jsx('span', { className: 'font-mono', style: FAINT, children: text(record.task_id) }) : null
                  ]
                }),
                jsx('div', {
                  className: 'mt-0.5 break-words',
                  style: MUTED,
                  children: text(record.summary)
                })
              ]
            }, `audit-${index}`))
          })
          : jsx(EmptyState, { title: t('auditEmpty') })
    ]
  })
}

// --- page -----------------------------------------------------------------------------

const TAB_KEYS = [
  ['overview', 'tabOverview'],
  ['conversations', 'tabConversations'],
  ['tasks', 'tabTasks'],
  ['card', 'tabCard'],
  ['traffic', 'tabTraffic'],
  ['audit', 'tabAudit']
]

function A2APage({ ctx }) {
  const t = usePluginI18n(PLUGIN_ID)
  const viewport = useValue(host.state.viewport)
  // Plugin-level running indicator: true whenever any exchange is in flight,
  // regardless of which tab is selected or whether Conversations was mounted.
  const anyRunning = useValue(hasRunningExchange)
  const api = useMemo(() => createConsoleApi(ctx), [ctx])
  const notify = useMemo(() => (error, fallback) => host.notifyError(error, fallback), [])
  const statusQuery = useQuery({
    queryKey: [PLUGIN_ID, 'status'],
    queryFn: () => api.status(),
    refetchInterval: 30_000
  })
  const peersQuery = useQuery({
    queryKey: [PLUGIN_ID, 'peers', 'probes'],
    queryFn: () => api.peersProbed(),
    refetchInterval: 30_000,
    staleTime: 15_000,
    enabled: statusQuery.data ? Boolean(statusQuery.data.available) : true
  })
  const status = statusQuery.data
  const backendDown = Boolean(statusQuery.error) || Boolean(status && status.available === false)
  const peers = list(peersQuery.data?.peers)
  const [selectedPeer, setSelectedPeer] = useState('')
  const [tab, setTab] = useState('overview')

  useEffect(() => {
    if (!selectedPeer && peers.length) setSelectedPeer(peers[0].name)
  }, [peers, selectedPeer])

  const narrow = Boolean(viewport?.narrow)

  return jsx('div', {
    className: 'h-full min-w-0 w-full overflow-y-auto',
    children: jsx('main', {
      className: 'mx-auto flex w-full flex-col gap-4 p-4',
      style: { boxSizing: 'border-box', maxWidth: '80rem', minWidth: 0 },
      children: jsxs(Fragment, {
        children: [
          jsxs('header', {
            className: 'space-y-1',
            children: [
              jsx('h2', { className: 'text-xl font-semibold', children: t('titleFull') }),
              jsx('p', { className: 'text-sm', style: MUTED, children: t('subtitle') })
            ]
          }),
          backendDown
            ? jsx(UnavailableBanner, { statusQuery, t })
            : status
              ? jsx(StatusStrip, { status, t })
              : jsx(Skeleton, { className: 'h-6 w-full max-w-xl', 'data-a2a-status': 'loading' }),
          jsx(Tabs, {
            value: tab,
            onValueChange: setTab,
            children: jsxs(Fragment, {
              children: [
                jsx(TabsList, {
                  className: 'w-full justify-start overflow-x-auto',
                  children: TAB_KEYS.map(([key, labelKey]) => {
                    // The Conversations tab wears the running arc while any
                    // exchange is in flight — same app-global classes as the
                    // session row, independent of the tab's selection state.
                    const showArc = key === 'conversations' && anyRunning
                    return jsxs(TabsTrigger, {
                      value: key,
                      className: showArc ? 'relative' : undefined,
                      children: [
                        showArc ? jsx('span', { 'aria-hidden': 'true', className: 'arc-border arc-row' }) : null,
                        t(labelKey)
                      ]
                    }, key)
                  })
                }),
                statusQuery.isLoading && !status
                  ? jsx(PageSkeleton, {})
                  : jsx('div', {
                    className: 'min-h-0',
                    children: [
                      tab === 'overview'
                        ? jsx(OverviewTab, { status, peersQuery, selectedPeer, onSelectPeer: setSelectedPeer, t })
                        : null,
                      tab === 'conversations'
                        ? jsx(ConversationsTab, { api, selectedPeer, narrow, t, notify })
                        : null,
                      tab === 'tasks' ? jsx(TasksTab, { api, selectedPeer, t, notify }) : null,
                      tab === 'card' ? jsx(CardTab, { api, selectedPeer, t, notify }) : null,
                      tab === 'traffic' ? jsx(TrafficTab, { api, peers: peers.map(entry => entry.name), t, notify }) : null,
                      tab === 'audit' ? jsx(AuditTab, { api, t }) : null
                    ].filter(Boolean)
                  })
              ]
            })
          })
        ]
      })
    })
  })
}

// --- registration ----------------------------------------------------------------------

export default {
  id: PLUGIN_ID,
  name: PLUGIN_NAME,
  version: VERSION,
  register(ctx) {
    ctx.i18n.register(bundles)

    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      data: { path: PLUGIN_ROUTE },
      render: () => jsx(A2APage, { ctx })
    })

    // Sidebar labels are static strings captured at registration time, so the
    // nav row (and the palette entry) re-register on a locale switch — and on
    // a running-state flip (the only chrome the app lets us change; the
    // SidebarNavContribution payload carries no runtime slot, only path/label/
    // codicon). Keep the latest disposers so each re-registration replaces the
    // previous one; at most one row and one palette entry are ever live.
    let disposeChrome = () => {}
    const contributeChrome = () => {
      disposeChrome()
      const running = hasRunningExchange.get()
      disposeChrome = ctx.registerMany([
        {
          id: 'nav',
          area: SIDEBAR_NAV_AREA,
          data: {
            path: PLUGIN_ROUTE,
            label: running ? ctx.i18n.t('navRunning') : ctx.i18n.t('title'),
            codicon: running ? 'sync' : 'comment-discussion'
          }
        },
        {
          id: 'open',
          area: PALETTE_AREA,
          data: {
            id: `${PLUGIN_ID}.open`,
            label: ctx.i18n.t('openCommand'),
            keywords: ['a2a', 'agents', 'console', 'peers', 'hermes'],
            run: () => host.navigate(PLUGIN_ROUTE)
          }
        }
      ])
    }
    // The initial contribution and every running-state flip go through the
    // subscription (nanostores subscribe fires immediately with the current
    // value). Locale switches keep their own listener; both write the row from
    // the current state, so the effects compose (running + new locale).
    ctx.i18n.onLocaleChange(contributeChrome)
    ctx.onDispose(hasRunningExchange.subscribe(contributeChrome))

    // The plugin-level running-state engine tracks in-flight exchanges for the
    // sidebar row and the tab indicator. It owns its own task.update
    // subscription (with the payload) and gateway.ready / retry reconciles.
    startRunningStateEngine(ctx)

    // Live events: streaming exchange updates and new traffic records refresh
    // the matching queries. The task.update handler also marks the conversation
    // thread queries stale: the worker persists the question shortly after the
    // POST /call response and the agent reply at the terminal state, so neither
    // moment lines up with the mutations' own refetch. REST polling (see
    // ConversationsTab) stays the fallback.
    ctx.onEvent('plugin.hermes-a2a-ui.task.update', () => {
      queryClient.invalidateQueries({ queryKey: [PLUGIN_ID, 'exchange'] })
      queryClient.invalidateQueries({ queryKey: [PLUGIN_ID, 'conversations'] })
      queryClient.invalidateQueries({ queryKey: [PLUGIN_ID, 'conversation'] })
    })
    ctx.onEvent('plugin.hermes-a2a-ui.traffic.new', () => {
      queryClient.invalidateQueries({ queryKey: [PLUGIN_ID, 'traffic'] })
    })
  }
}

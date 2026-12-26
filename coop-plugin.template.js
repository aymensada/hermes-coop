/**
 * Hermes Coop — desktop plugin: "Party".
 *
 * Person icon in the status bar (lower bar) toggles the floating Party card.
 * The card renders in the chat-overlay layer — anchored right, bottom edge
 * just above the composer — so it sits over the session exactly like the
 * illustrated box, immune to the status bar's own CSS. NO navigation anywhere
 * in this plugin (toggling/closing can never start a new session).
 * Extra launchers: classic-shell titlebar tool, ⌘K palette row, mod+alt+p.
 * v9: Invite/Join collapsible row in the card; ⚙ Settings opens the card as a
 * BIGGER floating overlay panel (same layer) — presence toggle, per-friend
 * ask-permission placeholder, per-friend remove (revokes → 403).
 * v10: join needs an explicit confirm step — the plugin decodes the invite
 * code client-side (base64url JSON; no HMAC verify — that needs the
 * inviter's token) and shows 'Join <name> at <ip>?' before POSTing; coopd
 * error slugs are mapped to human sentences.
 * Talks to coopd over Tailscale; polls every 5s.
 * Install: <hermes home>/desktop-plugins/coop/plugin.js, then ⌘K → Reload desktop plugins.
 */
import { cn, useQuery, CHAT_OVERLAY_AREA, useChatOverlay, STATUSBAR_AREAS, PALETTE_AREA, KEYBINDS_AREA } from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useState, useSyncExternalStore } from 'react'

const ID = 'coop'
const BASE = '__BASE__'
const TOKEN = '__TOKEN__'   // this machine's per-friend secret (reads)
const HUB_TOKEN = '__TOKEN__' // hub's local token (invite/settings/friend routes are local-only)

async function api(path) {
  const localOnly = path.startsWith('/settings')
  const res = await fetch(BASE + path, {
    headers: { Authorization: 'Bearer ' + (localOnly ? HUB_TOKEN : TOKEN) }
  })
  if (!res.ok) throw new Error('coopd ' + res.status)
  return res.json()
}

async function apiPost(path, body) {
  // Local-only routes (invite/settings/friend/pin + DELETE) authenticate with
  // the hub's local token; everything else uses this machine's per-friend secret.
  const localOnly = path.startsWith('/invite') || path.startsWith('/settings') || path.startsWith('/friend') || path.startsWith('/pin')
  const bearer = localOnly ? HUB_TOKEN : TOKEN
  const res = await fetch(BASE + path, {
    method: 'POST',
    headers: { Authorization: 'Bearer ' + bearer, 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {})
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) throw new Error(data.error || ('coopd ' + res.status))
  return data
}

async function apiDelete(path) {
  const res = await fetch(BASE + path, {
    method: 'DELETE',
    headers: { Authorization: 'Bearer ' + HUB_TOKEN }
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) throw new Error(data.error || ('coopd ' + res.status))
  return data
}

const STATE_ORDER = ['proposed', 'accepted', 'in_progress', 'blocked', 'interrupted', 'done']

const PERSON_ICON = jsx('svg', {
  viewBox: '0 0 24 24', width: 15, height: 15, fill: 'none',
  stroke: 'currentColor', strokeWidth: 2, strokeLinecap: 'round', strokeLinejoin: 'round',
  'aria-hidden': true,
  children: [
    jsx('path', { d: 'M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2' }),
    jsx('circle', { cx: 12, cy: 7, r: 4 })
  ]
})

// ── Card visibility store — module-level so every surface toggles ONE card ──
let cardOpen = false
const cardListeners = new Set()
let cardExpanded = false
const expandedListeners = new Set()

function setExpanded(value) {
  if (cardExpanded === value) return
  cardExpanded = value
  expandedListeners.forEach(listener => listener())
}

function setCardOpen(value) {
  if (cardOpen === value) return
  cardOpen = value
  if (!value) setExpanded(false) // closing the card always collapses Settings
  cardListeners.forEach(listener => listener())
}

function toggleCard() {
  setCardOpen(!cardOpen)
}

function useCardOpen() {
  return useSyncExternalStore(
    listener => {
      cardListeners.add(listener)
      return () => cardListeners.delete(listener)
    },
    () => cardOpen
  )
}

function useExpanded() {
  return useSyncExternalStore(
    listener => {
      expandedListeners.add(listener)
      return () => expandedListeners.delete(listener)
    },
    () => cardExpanded
  )
}

function Dot({ online }) {
  return jsx('span', {
    className: 'inline-block h-2 w-2 rounded-full shrink-0',
    style: { background: online ? 'var(--ui-accent)' : 'var(--ui-stroke-secondary)' }
  })
}

function Friends({ data }) {
  const friends = (data && data.friends) || []
  if (!friends.length) return jsx('div', { className: 'text-(--ui-text-quaternary) text-xs p-2', children: 'no friends yet' })
  return jsx('div', {
    className: 'flex flex-col',
    children: friends.map(f => jsxs('div', {
      className: 'flex items-start gap-2.5 px-2 py-2 border-b border-(--ui-stroke-secondary) last:border-b-0',
      children: [
        jsx(Dot, { online: f.status === 'online' || f.status === 'working' }),
        jsxs('div', { className: 'flex flex-col min-w-0', children: [
          jsx('div', { className: 'text-sm text-foreground truncate', children: f.name }),
          jsx('div', { className: 'text-xs text-(--ui-text-tertiary) truncate', children: f.working_on || f.status })
        ] })
      ]
    }, f.name))
  })
}

function Tasks({ data }) {
  const tasks = ((data && data.tasks) || []).slice().sort(
    (a, b) => STATE_ORDER.indexOf(a.state) - STATE_ORDER.indexOf(b.state))
  if (!tasks.length) return jsx('div', { className: 'text-(--ui-text-quaternary) text-xs p-2', children: 'no tasks' })
  return jsx('div', {
    className: 'flex flex-col',
    children: tasks.map(t => jsxs('div', {
      className: 'flex items-center gap-2 px-2 py-2 border-b border-(--ui-stroke-secondary) last:border-b-0',
      children: [
        jsx('span', {
          className: 'text-[0.625rem] text-(--ui-text-quaternary) font-mono shrink-0',
          children: t.task_id
        }),
        jsx('span', { className: 'text-sm text-foreground truncate flex-1', children: t.title }),
        jsx('span', {
          className: cn('text-[0.625rem] px-1.5 py-0.5 rounded-full border border-(--ui-stroke-secondary) text-(--ui-text-tertiary) shrink-0',
            t.state === 'done' && 'text-(--ui-text-quaternary) line-through'),
          children: t.state
        })
      ]
    }, t.task_id))
  })
}

// ── Pins — shared .md docs: list / read / create / delete ───────────────────
function Pins({ data, refetch }) {
  const pins = (data && data.pins) || []
  const [openId, setOpenId] = useState(null)   // pin being read
  const [body, setBody] = useState('')         // content of the open pin
  const [composing, setComposing] = useState(false)
  const [title, setTitle] = useState('')
  const [content, setContent] = useState('')
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null)
  const open = async (id) => {
    setOpenId(id); setBody('loading…'); setMsg(null)
    try { setBody((await api('/pin/' + id)).content) } catch (e) { setBody('⚠ ' + e.message) }
  }
  const del = async (id) => {
    setBusy(true); setMsg(null)
    try { await apiDelete('/pin/' + id); setOpenId(null); refetch() } catch (e) { setMsg({ kind: 'err', text: e.message }) }
    setBusy(false)
  }
  const publish = async () => {
    setBusy(true); setMsg(null)
    try { await apiPost('/pin', { title: title.trim(), content }); setTitle(''); setContent(''); setComposing(false); refetch() } catch (e) { setMsg({ kind: 'err', text: e.message }) }
    setBusy(false)
  }
  if (composing) return jsx('div', { className: 'flex flex-col gap-1.5 p-2', children: [
    jsx('input', { value: title, onChange: e => setTitle(e.target.value), placeholder: 'title',
      className: 'bg-transparent border border-(--ui-stroke-secondary) rounded-md px-2 py-1 text-sm text-foreground outline-none focus:border-(--ui-accent)' }),
    jsx('textarea', { value: content, onChange: e => setContent(e.target.value), placeholder: 'markdown content…', rows: 6,
      className: 'bg-transparent border border-(--ui-stroke-secondary) rounded-md px-2 py-1 text-sm text-foreground outline-none focus:border-(--ui-accent) resize-y' }),
    jsxs('div', { className: 'flex gap-2', children: [
      jsx('button', { type: 'button', disabled: busy || !title.trim() || !content.trim(), onClick: publish,
        className: 'text-xs px-2 py-1 rounded-md bg-(--ui-accent) text-(--ui-accent-foreground) disabled:opacity-40', children: 'Publish' }),
      jsx('button', { type: 'button', onClick: () => setComposing(false),
        className: 'text-xs px-2 py-1 text-(--ui-text-tertiary) hover:text-(--ui-text-secondary)', children: 'Cancel' })
    ] }),
    msg && jsx('div', { className: 'text-xs text-red-400', children: msg.text })
  ] })
  if (openId) return jsx('div', { className: 'flex flex-col p-2 gap-1.5', children: [
    jsxs('div', { className: 'flex items-center', children: [
      jsx('button', { type: 'button', onClick: () => setOpenId(null), className: 'text-xs text-(--ui-text-tertiary) hover:text-(--ui-text-secondary)', children: '← pins' }),
      jsx('button', { type: 'button', disabled: busy, onClick: () => del(openId),
        className: 'ml-auto text-xs text-red-400 hover:text-red-300 disabled:opacity-40', children: 'Delete (redact)' })
    ] }),
    jsx('pre', { className: 'text-xs text-foreground whitespace-pre-wrap font-mono bg-(--ui-bg-base) rounded-md p-2 overflow-y-auto max-h-56', children: body }),
    msg && jsx('div', { className: 'text-xs text-red-400', children: msg.text })
  ] })
  return jsxs('div', { className: 'flex flex-col', children: [
    jsx('button', { type: 'button', onClick: () => setComposing(true),
      className: 'text-xs text-(--ui-accent) hover:opacity-80 px-2 py-1.5 text-left', children: '+ share a .md pin' }),
    !pins.length
      ? jsx('div', { className: 'text-(--ui-text-quaternary) text-xs px-2 pb-2', children: 'no pins yet — publish one for your crew' })
      : pins.map(p => jsxs('button', {
          type: 'button', onClick: () => open(p.pin_id),
          className: 'px-2 py-1.5 border-b border-(--ui-stroke-secondary) last:border-b-0 text-left hover:bg-(--ui-bg-base) transition-colors',
          children: [
            jsx('div', { className: 'text-sm text-foreground', children: p.title }),
            jsx('div', { className: 'text-[0.625rem] text-(--ui-text-quaternary)', children: 'v' + p.version })
          ]
        }, p.pin_id)),
    msg && jsx('div', { className: 'text-xs text-red-400 px-2 pb-2', children: msg.text })
  ] })
}

function Activity({ data }) {
  const events = (data && data.events) || []
  if (!events.length) return jsx('div', { className: 'text-(--ui-text-quaternary) text-xs p-2', children: 'quiet — nothing yet' })
  return jsx('div', {
    className: 'flex flex-col',
    children: events.map((e, i) => jsxs('div', {
      className: 'px-2 py-2 border-b border-(--ui-stroke-secondary) last:border-b-0',
      children: [
        jsxs('div', { className: 'flex items-center gap-2', children: [
          jsx('span', { className: 'text-[0.625rem] uppercase tracking-wide text-(--ui-text-quaternary)', children: e.kind }),
          jsx('span', { className: 'text-xs text-(--ui-text-tertiary) ml-auto', children: (e.ts || '').replace('T', ' ').replace('Z', '') })
        ] }),
        jsx('div', { className: 'text-sm text-foreground', children: e.message })
      ]
    }, i))
  })
}

// ── Invite / Join — collapsible row inside the Party card ──────────────────
// The code's HMAC needs the inviter's token, which the joiner doesn't hold,
// so the plugin only DECODES the payload client-side (base64url JSON) to
// show who you're joining and makes you confirm before anything is POSTed.

function decodeCode(code) {
  try {
    const b64 = code.trim().split('.')[0]
    const json = atob(b64.replace(/-/g, '+').replace(/_/g, '/'))
    const p = JSON.parse(json)
    if (!p || typeof p.name !== 'string' || typeof p.ts_ip !== 'string') return null
    return p
  } catch { return null }
}

const JOIN_ERRORS = {
  handshake_unreachable: "couldn't reach the inviter — are you both on Tailscale?",
  handshake_failed: 'the inviter rejected the handshake — ask for a fresh code',
  code_expired: 'that invite expired — ask for a new one',
  invalid_code: "that code doesn't look right — copy it again",
  name_taken: 'a friend with that name already exists here',
  token_used: 'that invite was already used — ask for a new one',
  token_expired: 'that invite expired — ask for a new one',
  unknown_token: 'that invite was already used or expired — ask for a new one',
  rate_limited: 'too many attempts — wait a minute and try again',
  identity_mismatch: 'that request was refused — wrong identity on the envelope'
}
const joinErrorText = slug => JOIN_ERRORS[slug] || ('coopd error: ' + slug)

function InviteRow() {
  const [open, setOpen] = useState(false)
  const [code, setCode] = useState('')
  const [copied, setCopied] = useState(false)
  const [joinCode, setJoinCode] = useState('')
  const [pending, setPending] = useState(null) // decoded {name, ts_ip, exp} awaiting confirm
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null) // {kind:'ok'|'err', text}

  const createInvite = async () => {
    setBusy(true); setMsg(null); setCopied(false)
    try {
      const r = await apiPost('/invite/create')
      setCode(r.code)
    } catch (e) {
      setMsg({ kind: 'err', text: joinErrorText(String(e.message || e)) })
    }
    setBusy(false)
  }
  const copyCode = async () => {
    try {
      await navigator.clipboard.writeText(code)
      setCopied(true)
    } catch { setCopied(false) }
  }
  const stageJoin = () => {
    const c = joinCode.trim()
    if (!c || busy) return
    setMsg(null)
    const p = decodeCode(c)
    if (!p) { setMsg({ kind: 'err', text: JOIN_ERRORS.invalid_code }); return }
    setPending(p)
  }
  const confirmJoin = async () => {
    if (!pending || busy) return
    setBusy(true); setMsg(null)
    try {
      const r = await apiPost('/invite/join', { code: joinCode.trim() })
      setMsg({ kind: 'ok', text: 'joined ' + r.friend.name })
      setJoinCode(''); setPending(null)
    } catch (e) {
      setMsg({ kind: 'err', text: joinErrorText(String(e.message || e)) })
    }
    setBusy(false)
  }

  return jsxs('div', {
    className: 'border-t border-(--ui-stroke-secondary)',
    children: [
      jsx('button', {
        type: 'button',
        onClick: () => setOpen(!open),
        className: 'w-full flex items-center gap-1.5 px-3 py-2 text-xs text-(--ui-text-tertiary) hover:text-(--ui-text-secondary) transition-colors',
        children: [
          jsx('span', { className: 'text-[0.625rem]', children: open ? '▾' : '▸' }),
          jsx('span', { children: 'Invite / Join' })
        ]
      }),
      open && jsxs('div', { className: 'px-3 pb-3 flex flex-col gap-2', children: [
        jsx('button', {
          type: 'button',
          disabled: busy,
          onClick: createInvite,
          className: 'text-xs px-2 py-1.5 rounded-md border border-(--ui-stroke-secondary) text-foreground hover:border-(--ui-accent) transition-colors disabled:opacity-50 self-start',
          children: 'Create invite code'
        }),
        code && jsxs('div', { className: 'flex flex-col gap-1', children: [
          jsxs('div', { className: 'flex items-center gap-2', children: [
            jsx('code', {
              className: 'flex-1 text-[0.625rem] font-mono text-(--ui-text-secondary) bg-(--ui-bg-base) rounded px-2 py-1 break-all select-text',
              children: code
            }),
            jsx('button', {
              type: 'button',
              onClick: copyCode,
              className: 'text-[0.625rem] text-(--ui-text-tertiary) hover:text-(--ui-text-secondary) transition-colors shrink-0',
              children: copied ? 'copied ✓' : 'copy'
            })
          ] }),
          jsx('div', { className: 'text-[0.625rem] text-(--ui-text-quaternary)', children: 'one-time, expires in 15 min' })
        ] }),
        jsxs('div', { className: 'flex items-center gap-2', children: [
          jsx('input', {
            value: joinCode,
            placeholder: "paste a friend's code…",
            onChange: e => { setJoinCode(e.target.value); setPending(null) },
            className: 'flex-1 min-w-0 text-xs bg-(--ui-bg-base) border border-(--ui-stroke-secondary) rounded-md px-2 py-1.5 text-foreground outline-none focus:border-(--ui-accent)',
            onKeyDown: e => { if (e.key === 'Enter') stageJoin() }
          }),
          jsx('button', {
            type: 'button',
            disabled: busy || !joinCode.trim(),
            onClick: stageJoin,
            className: 'text-xs px-2 py-1.5 rounded-md border border-(--ui-stroke-secondary) text-foreground hover:border-(--ui-accent) transition-colors disabled:opacity-50 shrink-0',
            children: 'Join'
          })
        ] }),
        pending && jsxs('div', {
          className: 'flex items-center gap-2 rounded-md border border-(--ui-accent) px-2 py-1.5',
          children: [
            jsxs('div', { className: 'flex flex-col min-w-0 flex-1', children: [
              jsx('div', { className: 'text-xs text-foreground truncate',
                children: 'Join ' + pending.name + ' at ' + pending.ts_ip + '?' }),
              pending.exp && pending.exp * 1000 < Date.now()
                ? jsx('div', { className: 'text-[0.625rem] text-(--ui-danger, #e5484d)', children: 'that code looks expired' })
                : null
            ] }),
            jsx('button', {
              type: 'button',
              disabled: busy,
              onClick: confirmJoin,
              className: 'text-xs px-2 py-1 rounded-md border border-(--ui-accent) text-(--ui-accent) hover:opacity-80 transition-colors disabled:opacity-50 shrink-0',
              children: 'Confirm'
            }),
            jsx('button', {
              type: 'button',
              onClick: () => setPending(null),
              className: 'text-[0.625rem] text-(--ui-text-quaternary) hover:text-(--ui-text-secondary) transition-colors shrink-0',
              children: 'cancel'
            })
          ]
        }),
        msg && jsx('div', {
          className: msg.kind === 'ok'
            ? 'text-xs text-(--ui-accent)'
            : 'text-xs text-(--ui-danger, #e5484d)',
          children: msg.text
        })
      ] })
    ]
  })
}

// ── Settings — expanded overlay panel (same layer, bigger box) ─────────────
function SettingsPanel({ friends, refetchFriends }) {
  const settings = useQuery({ queryKey: ['coop', 'settings'], queryFn: () => api('/settings'), retry: 1 })
  const [confirm, setConfirm] = useState(null) // friend name awaiting confirm
  const presenceOn = settings.data && settings.data.settings
    ? settings.data.settings.presence_enabled !== false
    : true

  const togglePresence = async () => {
    try {
      await apiPost('/settings', { presence_enabled: !presenceOn })
      settings.refetch()
    } catch { /* chip stays as-is; next poll corrects */ }
  }
  const removeFriend = async name => {
    try {
      await apiPost('/friend/remove', { name })
    } catch { /* keep row; next poll corrects */ }
    setConfirm(null)
    refetchFriends && refetchFriends()
  }

  return jsxs('div', { className: 'flex flex-col overflow-y-auto', children: [
    jsxs('div', { className: 'flex flex-col gap-1 px-3 py-3 border-b border-(--ui-stroke-secondary)', children: [
      jsx('div', { className: 'text-[0.625rem] uppercase tracking-wide text-(--ui-text-quaternary)', children: 'presence' }),
      jsxs('label', { className: 'flex items-center gap-2.5 cursor-pointer', children: [
        jsx('input', {
          type: 'checkbox',
          checked: !presenceOn,
          onChange: togglePresence,
          className: 'accent-(--ui-accent)'
        }),
        jsxs('span', { className: 'text-sm text-foreground', children: [
          'Disable presence',
          jsx('span', { className: 'text-xs text-(--ui-text-quaternary) ml-2', children: presenceOn ? 'friends can see you' : 'you appear offline' })
        ] })
      ] })
    ] }),
    jsxs('div', { className: 'flex flex-col px-3 py-3', children: [
      jsx('div', { className: 'text-[0.625rem] uppercase tracking-wide text-(--ui-text-quaternary) mb-1', children: 'friends' }),
      !friends.length && jsx('div', { className: 'text-xs text-(--ui-text-quaternary) py-1', children: 'no friends yet' }),
      friends.map(f => jsxs('div', {
        className: 'flex items-center gap-2.5 py-2 border-b border-(--ui-stroke-secondary) last:border-b-0',
        children: [
          jsx('span', { className: 'text-sm text-foreground flex-1 truncate', children: f.name }),
          jsx('label', {
            className: 'flex items-center gap-1.5 text-[0.625rem] text-(--ui-text-quaternary) cursor-not-allowed opacity-60 shrink-0',
            title: 'ask permission before running — coming soon',
            children: [
              jsx('input', { type: 'checkbox', disabled: true, checked: false, readOnly: true }),
              'ask permission'
            ]
          }),
          confirm === f.name
            ? jsx('button', {
              type: 'button',
              onClick: () => removeFriend(f.name),
              className: 'text-[0.625rem] px-1.5 py-0.5 rounded border border-(--ui-danger, #e5484d) text-(--ui-danger, #e5484d) shrink-0',
              children: 'confirm remove'
            })
            : jsx('button', {
              type: 'button',
              onClick: () => setConfirm(f.name),
              className: 'text-[0.625rem] text-(--ui-text-quaternary) hover:text-(--ui-danger, #e5484d) transition-colors shrink-0',
              children: 'remove'
            })
        ]
      }, f.name)),
      jsx('div', { className: 'text-[0.625rem] text-(--ui-text-quaternary) mt-2', children: 'removing revokes their access instantly (403)' })
    ] })
  ] })
}

function PartyCard() {
  const expanded = useExpanded()
  const [tab, setTab] = useState('friends')
  const presence = useQuery({ queryKey: ['coop', 'presence'], queryFn: () => api('/presence'), refetchInterval: 5000, retry: 1 })
  const tasks = useQuery({ queryKey: ['coop', 'tasks'], queryFn: () => api('/tasks'), refetchInterval: 5000, retry: 1 })
  const activity = useQuery({ queryKey: ['coop', 'activity'], queryFn: () => api('/activity'), refetchInterval: 5000, retry: 1 })

  const friends = (presence.data && presence.data.friends) || []
  const pins = useQuery({ queryKey: ['coop', 'pins'], queryFn: () => api('/pins'), refetchInterval: 15000, retry: 1 })
  const tabs = [['friends', 'Friends'], ['tasks', 'Tasks'], ['pins', 'Pins'], ['activity', 'Activity']]
  const activeData = tab === 'friends' ? presence.data : tab === 'tasks' ? tasks.data : tab === 'pins' ? pins.data : activity.data
  const isLoading = tab === 'friends' ? presence.isLoading : tab === 'tasks' ? tasks.isLoading : tab === 'pins' ? pins.isLoading : activity.isLoading
  const isError = tab === 'friends' ? presence.isError : tab === 'tasks' ? tasks.isError : tab === 'pins' ? pins.isError : activity.isError
  const View = tab === 'friends' ? Friends : tab === 'tasks' ? Tasks : tab === 'pins' ? Pins : Activity

  return jsxs('div', {
    className: 'w-full max-h-full flex flex-col rounded-xl border border-(--ui-stroke-secondary) bg-(--ui-bg-elevated) shadow-xl overflow-hidden',
    children: [
      jsxs('div', { className: 'flex items-center gap-2 px-3 pt-2.5 pb-2 border-b border-(--ui-stroke-secondary)', children: [
        jsx('span', { className: 'text-sm font-medium text-foreground', children: 'Party' }),
        jsx('span', { className: 'text-[0.625rem] text-(--ui-text-quaternary)', children: 'your crew' }),
        jsx('button', {
          type: 'button',
          title: 'settings',
          'aria-label': 'Party settings',
          'aria-pressed': expanded,
          onClick: () => setExpanded(!expanded),
          className: 'ml-auto text-(--ui-text-quaternary) hover:text-(--ui-text-secondary) transition-colors text-sm leading-none px-1',
          style: { color: expanded ? 'var(--ui-accent)' : undefined },
          children: '⚙'
        }),
        jsx('button', {
          type: 'button',
          title: 'close',
          onClick: () => setCardOpen(false),
          className: 'text-(--ui-text-quaternary) hover:text-(--ui-text-secondary) transition-colors text-sm leading-none px-1',
          children: '×'
        })
      ] }),
      expanded
        ? jsx(SettingsPanel, { friends, refetchFriends: presence.refetch })
        : jsxs('div', { className: 'flex flex-col min-h-0 flex-1', children: [
          jsxs('div', { className: 'flex gap-3 px-3 py-1.5 border-b border-(--ui-stroke-secondary)', children: [
            tabs.map(([key, label]) =>
              jsx('button', {
                type: 'button',
                onClick: () => setTab(key),
                className: cn('text-xs pb-1 border-b-2 transition-colors',
                  tab === key
                    ? 'text-foreground border-(--ui-accent)'
                    : 'text-(--ui-text-tertiary) border-transparent hover:text-(--ui-text-secondary)'),
                children: label
              }, key))
          ] }),
          jsx('div', { className: 'overflow-y-auto', children:
            isError
              ? jsx('div', { className: 'text-(--ui-text-quaternary) text-xs p-3', children: 'coopd unreachable — is the Tailscale link up?' })
              : isLoading
                ? jsx('div', { className: 'text-(--ui-text-quaternary) text-xs p-3', children: 'syncing…' })
                : tab === 'pins'
                  ? jsx(Pins, { data: pins.data, refetch: pins.refetch })
                  : jsx(View, { data: activeData })
          }),
          jsx(InviteRow, {})
        ] })
    ]
  })
}

/** Chat-overlay tile: the card's actual mount. Anchored right, bottom edge
 *  12px above the composer — the layer spans the chat viewport, so the card
 *  sits over the session exactly where the illustration put it. */
function PartyOverlayTile() {
  const open = useCardOpen()
  const expanded = useExpanded()
  const { width, height, composer } = useChatOverlay(0)
  if (!open) return null
  return jsx('div', {
    style: {
      position: 'absolute',
      right: 16,
      bottom: Math.max(8, height - composer.top + 12),
      width: expanded
        ? Math.min(560, Math.max(420, width - 48))
        : Math.min(320, Math.max(260, width - 32)),
      maxHeight: Math.max(200, composer.top - 40),
      pointerEvents: 'auto',
      display: 'flex',
      flexDirection: 'column'
    },
    children: jsx(PartyCard, {})
  })
}

/** Statusbar chip: the person button — toggles the card in place. No
 *  navigation, and no card mounted inside the bar (so no clipping). */
function PartyToggle() {
  const open = useCardOpen()
  return jsx('button', {
    type: 'button',
    title: 'Party',
    'aria-label': 'Party',
    'aria-pressed': open,
    onClick: toggleCard,
    className: 'inline-flex items-center justify-center cursor-pointer bg-transparent border-none p-0.5 rounded transition-colors hover:text-(--ui-text-secondary)',
    style: { color: open ? 'var(--ui-accent)' : 'inherit' },
    children: PERSON_ICON
  })
}

export default {
  id: ID, // must match the folder name
  name: 'Hermes Coop',
  register(ctx) {
    // The card's real mount: chat overlay layer (right side, above composer).
    ctx.register({
      id: 'card',
      area: CHAT_OVERLAY_AREA,
      render: () => jsx(PartyOverlayTile, {})
    })
    // Toggle surface: person icon in the status bar (lower bar).
    ctx.register({
      id: 'toggle',
      area: STATUSBAR_AREAS.right,
      order: 500,
      render: () => jsx(PartyToggle, {})
    })
    // Classic-shell titlebar tool (parked band on the redesign; free).
    ctx.register({
      id: 'tool',
      area: 'titleBar.tools.right',
      data: {
        id: 'party',
        label: 'Party',
        icon: PERSON_ICON,
        onSelect: () => toggleCard()
      }
    })
    // ⌘K palette row — toggles in place, no navigation.
    ctx.register({
      id: 'palette',
      area: PALETTE_AREA,
      data: {
        id: 'party-toggle',
        label: 'Toggle Party card',
        keywords: ['party', 'coop', 'friends'],
        keepOpen: true,
        run: () => toggleCard()
      }
    })
    // Keybind — user-rebindable in Settings ▸ Keyboard Shortcuts.
    ctx.register({
      id: 'keybind',
      area: KEYBINDS_AREA,
      data: {
        id: 'party-toggle-key',
        label: 'Toggle Party card',
        category: 'Coop',
        defaults: ['mod+alt+p'],
        run: () => toggleCard()
      }
    })
  }
}

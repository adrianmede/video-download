'use strict'
const $ = (id) => document.getElementById(id)
const labels = {
  queued: '排队中',
  parsing: '正在解析',
  ready: '选择画质',
  downloading: '正在下载',
  merging: '正在合并音视频',
  completed: '文件已就绪',
  failed: '任务失败',
  expired: '文件已过期',
}
const active = (t) => ['queued', 'parsing', 'downloading', 'merging'].includes(t.status)
const formatDate = (value) =>
  new Date(value).toLocaleString('zh-CN', {
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
const bytes = (value) =>
  value >= 1048576 ? (value / 1048576).toFixed(1) + ' MB' : Math.ceil(value / 1024) + ' KB'
const duration = (s) => Math.floor(s / 60) + ':' + String(Math.floor(s % 60)).padStart(2, '0')
const route = (t) => '/api/tasks/' + encodeURIComponent(t.id)
const choices = new Map()
let tasks = [],
  selected,
  timer,
  revision = 0,
  unlocked = false,
  busy = false

function node(name, text, style) {
  const el = document.createElement(name)
  if (text) el.textContent = text
  if (style) el.className = style
  return el
}
function button(text, run, style) {
  const el = node('button', text, style)
  el.type = 'button'
  el.onclick = run
  return el
}
function warn(text = '') {
  $('notice').textContent = text
  $('notice').hidden = !text
}
function session(open) {
  unlocked = open
  $('lock').hidden = open
  $('desk').hidden = $('exit').hidden = !open
  $('password').value = ''
  if (!open) {
    clearTimeout(timer)
    revision++
    tasks = []
    choices.clear()
    selected = undefined
    $('parse').reset()
    $('items').replaceChildren()
    $('result').replaceChildren()
    $('result').hidden = true
  }
}
async function api(path, method = 'GET', data) {
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 15000)
  try {
    const response = await fetch(path, {
      method,
      credentials: 'same-origin',
      cache: 'no-store',
      signal: controller.signal,
      headers: data ? { 'Content-Type': 'application/json' } : {},
      body: data ? JSON.stringify(data) : undefined,
    })
    if (response.status === 401) session(false)
    const result = await response.json()
    if (!response.ok || !result.ok) {
      const error = new Error(result.error?.message || '操作未完成，请重试。')
      error.report = true
      throw error
    }
    return result
  } catch (error) {
    if (error.report) throw error
    throw new Error('暂时无法连接电脑，请检查网络与服务状态。')
  } finally {
    clearTimeout(timeout)
  }
}
function schedule(delay) {
  clearTimeout(timer)
  if (unlocked && !document.hidden)
    timer = setTimeout(refresh, delay || (tasks.some(active) ? 1400 : 30000))
}
async function refresh() {
  if (!unlocked || busy) return
  const version = ++revision
  try {
    const result = await api('/api/tasks')
    if (version !== revision || !unlocked) return
    tasks = result.tasks
    if (!tasks.some((t) => t.id === selected)) selected = tasks[0]?.id
    render()
    schedule()
  } catch (e) {
    warn(e.message)
    schedule(6000)
  }
}
async function perform(work) {
  if (busy) return
  busy = true
  clearTimeout(timer)
  revision++
  warn()
  $('parse').querySelector('button[type=submit]').disabled = true
  $('login').querySelector('button[type=submit]').disabled = true
  try {
    await work()
  } catch (e) {
    warn(e.message)
    $('notice').scrollIntoView({ block: 'nearest' })
  } finally {
    busy = false
    $('parse').querySelector('button[type=submit]').disabled = false
    $('login').querySelector('button[type=submit]').disabled = false
    schedule()
  }
}
function display(task) {
  selected = task.id
  tasks = [task, ...tasks.filter((t) => t.id !== task.id)]
  render()
  $('result').scrollIntoView({ block: 'nearest' })
}
function advance(task, action) {
  if (action === 'retry' && task.errorCode === 'LICENSE') {
    $('link').value = task.url
    $('licensed').checked = false
    $('parse').scrollIntoView({ block: 'nearest' })
    $('licensed').focus()
    return
  }
  perform(async () => {
    const formatId = choices.get(task.id) || task.formatId
    const reply = await api(
      route(task) + '/' + action,
      'POST',
      action === 'download' ? { formatId } : {}
    )
    if (action === 'retry') choices.delete(task.id)
    display(reply.task)
  })
}
function removeTask(task) {
  if (!confirm('删除这条记录和电脑上的临时文件？已保存到设备的副本不会被删除。')) return
  perform(async () => {
    await api(route(task), 'DELETE')
    tasks = tasks.filter((t) => t.id !== task.id)
    choices.delete(task.id)
    if (selected === task.id) selected = tasks[0]?.id
    render()
  })
}
function saveLink(t, text, style) {
  const a = node('a', text, style)
  a.href = route(t) + '/file'
  a.download = ''
  return a
}
function label(t) {
  if (t.status === 'failed' && t.errorCode === 'LICENSE') return '需确认保存权限'
  return (
    labels[t.status] +
    (t.status === 'downloading' && Number.isFinite(t.progress) ? ' ' + Math.floor(t.progress) + '%' : '')
  )
}
function renderResult(t) {
  const box = $('result')
  box.replaceChildren()
  box.hidden = !t
  if (!t) return
  const row = node('div', '', 'row')
  const info = node('div')
  if (t.thumbnail && t.thumbnail === route(t) + '/cover') {
    const img = node('img')
    img.alt = ''
    img.src = t.thumbnail
    img.onerror = () => img.remove()
    row.append(img)
  }
  info.append(
    node('strong', t.title || t.platform + ' 视频'),
    node(
      'p',
      [t.platform, t.author, t.duration ? duration(t.duration) : null, t.size ? bytes(t.size) : null]
        .filter(Boolean)
        .join(' · ')
    ),
    node('b', label(t))
  )
  row.append(info)
  box.append(row)
  if (active(t)) {
    const progress = node('progress')
    progress.max = 100
    progress.setAttribute('aria-label', label(t))
    if (t.status === 'downloading' && Number.isFinite(t.progress)) progress.value = t.progress
    box.append(progress, node('small', '可以关闭页面，电脑会继续处理。'))
  } else if (t.status === 'ready') {
    const select = node('select')
    select.setAttribute('aria-label', '选择清晰度')
    for (const f of t.formats) {
      const option = node('option', f.label + (f.size ? ' · 约 ' + bytes(f.size) : ''))
      option.value = f.id
      option.selected = f.id === (choices.get(t.id) || t.formatId)
      select.append(option)
    }
    select.onchange = () => choices.set(t.id, select.value)
    box.append(
      select,
      button('下载到电脑', () => advance(t, 'download'), 'primary')
    )
  } else if (t.status === 'failed' || t.status === 'expired') {
    box.append(
      node('p', t.status === 'expired' ? '临时文件已清理，可重新解析。' : t.error, 'bad'),
      button(t.errorCode === 'LICENSE' ? '返回核对授权' : '重试解析', () => advance(t, 'retry'), 'primary')
    )
  } else if (t.status === 'completed') {
    box.append(
      saveLink(t, '保存到设备', 'primary'),
      node('small', '文件将在 ' + formatDate(t.expiresAt) + ' 自动删除。'),
      node('small', '安卓确认下载后到下载列表查看。iPhone 请在「文件」打开视频，点分享 → 存储视频。')
    )
  }
}
function render() {
  const items = $('items')
  items.replaceChildren()
  $('count').textContent = String(tasks.length)
  renderResult(tasks.find((t) => t.id === selected))
  if (!tasks.length) {
    const empty = node('div', '', 'empty')
    const img = node('img')
    img.src = '/icon.svg'
    img.alt = ''
    empty.append(img, node('strong', '还没有保存任务'), node('p', '解析后可以在这里继续下载。'))
    items.append(empty)
  }
  for (const task of tasks) {
    const item = node('article', '', 'item' + (task.id === selected ? ' target' : ''))
    const actions = node('div', '', 'actions')
    actions.append(
      button(task.status === 'ready' ? '选画质' : '查看', () => {
        selected = task.id
        render()
        $('result').scrollIntoView({ block: 'nearest' })
      })
    )
    if (task.status === 'completed') actions.append(saveLink(task, '保存'))
    if (['failed', 'expired'].includes(task.status))
      actions.append(button(task.errorCode === 'LICENSE' ? '核对授权' : '重试', () => advance(task, 'retry')))
    if (!active(task)) actions.append(button('删除', () => removeTask(task), 'remove'))
    item.append(
      node('strong', task.title || task.url),
      node('p', [task.platform, label(task), formatDate(task.createdAt)].join(' · ')),
      actions
    )
    items.append(item)
  }
}
$('login').onsubmit = (e) => {
  e.preventDefault()
  perform(async () => {
    await api('/api/login', 'POST', { password: $('password').value })
    session(true)
  }).then(refresh)
}
$('parse').onsubmit = (e) => {
  e.preventDefault()
  perform(async () => {
    const { task } = await api('/api/parse', 'POST', {
      text: $('link').value.trim(),
      licensed: $('licensed').checked,
    })
    $('parse').reset()
    display(task)
  })
}
$('exit').onclick = () =>
  perform(async () => {
    await api('/api/logout', 'POST', {})
    session(false)
  })
$('paste').onclick = async () => {
  try {
    const text = await navigator.clipboard.readText()
    if (!text) throw new Error()
    $('link').value = text
    warn()
  } catch {
    warn('请长按输入框或按 Ctrl + V 手动粘贴。')
  }
  $('link').focus()
}
$('guide').onclick = () => $('help').showModal()
$('close').onclick = () => $('help').close()
$('refresh').onclick = () => {
  warn()
  refresh()
}
document.addEventListener('visibilitychange', () => (document.hidden ? clearTimeout(timer) : refresh()))
async function start() {
  try {
    const result = await api('/api/session')
    warn()
    $('reconnect').hidden = true
    $('limit').textContent =
      '单文件上限 ' + bytes(result.maxFileBytes) + '，完成后保留 ' + result.retentionHours + ' 小时。'
    $('login').querySelector('button[type=submit]').disabled = false
    session(result.authenticated)
    if (unlocked) await refresh()
  } catch (e) {
    warn(e.message)
    $('reconnect').hidden = false
  }
}
$('reconnect').onclick = start
start()

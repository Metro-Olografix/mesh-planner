import { defineStore } from 'pinia'
import { ref } from 'vue'
import type { HardwareProfile, MeshNode, NodeCreate, NodeUpdate } from '../types'
import { getAccessToken } from '../auth'
import { useUIStore } from './ui'

const BASE = '/api'

export class ApiError extends Error {
  constructor(readonly status: number, body: string) {
    super(`${status} ${body}`)
  }
}

async function authFetch(url: string, opts: RequestInit = {}) {
  const token = await getAccessToken()
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(opts.headers as Record<string, string> ?? {}),
  }
  if (token) headers['Authorization'] = `Bearer ${token}`
  const res = await fetch(url, { ...opts, headers })
  if (!res.ok) throw new ApiError(res.status, await res.text())
  return res
}

interface Coverage {
  status: string | null
  computedAt?: string | null
  stamp: number
}

function coverageFields({ status, computedAt }: Coverage) {
  return { coverage_status: status, coverage_computed_at: computedAt }
}

/** Same rule as the node endpoints, for the raw values of the coverage endpoint. */
function effectiveStatus(raw: { status: string; invalidated?: boolean }) {
  return raw.invalidated && raw.status !== 'processing' ? 'invalidated' : raw.status
}

export const useNodesStore = defineStore('nodes', () => {
  const nodes = ref<MeshNode[]>([])
  const hardware = ref<HardwareProfile[]>([])
  const loading = ref(false)

  const uiStore = useUIStore()

  // Everything is stamped from one counter: responses with the moment their request
  // started, events with their arrival. Data never replaces data with a later stamp.
  let clock = 0
  let listStamp = 0                                // stamp of the current node list
  const nodeStamps = new Map<string, number>()     // id → stamp of the last change or removal
  const coverage = new Map<string, Coverage>()     // id → latest known, also for nodes not loaded

  function isCurrent(id: string, stamp: number) {
    return Math.max(nodeStamps.get(id) ?? 0, listStamp) <= stamp
  }

  /**
   * The one place where coverage information of any origin is compared.
   * Records it unless something newer is known, and returns the latest.
   */
  function noteCoverage(id: string, status: string | null, stamp: number, computedAt?: string | null): Coverage {
    const known = coverage.get(id)
    if (known && known.stamp > stamp) return known
    // Events carry no date: keep the previous one until a response brings the new one
    const latest = { status, computedAt: computedAt === undefined ? known?.computedAt : computedAt, stamp }
    coverage.set(id, latest)
    const node = nodes.value.find(n => n.id === id)
    if (node) Object.assign(node, coverageFields(latest))
    return latest
  }

  function withCoverage(node: MeshNode, stamp: number): MeshNode {
    const latest = noteCoverage(node.id, node.coverage_status, stamp, node.coverage_computed_at)
    return { ...node, ...coverageFields(latest) }
  }

  function applyNode(node: MeshNode, stamp: number) {
    const latest = withCoverage(node, stamp)
    if (!isCurrent(node.id, stamp)) return
    nodeStamps.set(node.id, stamp)
    const idx = nodes.value.findIndex(n => n.id === node.id)
    if (idx !== -1) nodes.value[idx] = latest
    else nodes.value.unshift(latest)
  }

  function removeNode(id: string, stamp: number) {
    nodeStamps.set(id, stamp)
    nodes.value = nodes.value.filter(n => n.id !== id)
  }

  /** Request about one node: a 404 means it is gone, or no longer visible to this user. */
  async function nodeFetch(id: string, path: string, stamp: number, opts: RequestInit = {}) {
    try {
      return await authFetch(`${BASE}${path}`, opts)
    } catch (err) {
      if (err instanceof ApiError && err.status === 404 && isCurrent(id, stamp)) {
        removeNode(id, stamp)
        uiStore.forgetNodeName(id)
      }
      throw err
    }
  }

  async function fetchNodes() {
    const stamp = ++clock
    loading.value = nodes.value.length === 0
    try {
      const res = await authFetch(`${BASE}/nodes/`)
      const list: MeshNode[] = await res.json()
      if (stamp < listStamp) return   // a newer list arrived first
      const listed = new Set(list.map(n => n.id))
      const newer = nodes.value.filter(n => !isCurrent(n.id, stamp))
      for (const n of nodes.value) {
        if (isCurrent(n.id, stamp) && !listed.has(n.id)) uiStore.forgetNodeName(n.id)
      }
      nodes.value = [
        ...newer,
        ...list.filter(n => isCurrent(n.id, stamp)).map(n => withCoverage(n, stamp)),
      ]
      listStamp = stamp
    } finally {
      loading.value = false
    }
  }

  async function fetchHardware() {
    const res = await authFetch(`${BASE}/hardware/`)
    hardware.value = await res.json()
  }

  async function createNode(payload: NodeCreate): Promise<MeshNode> {
    const stamp = ++clock
    const res = await authFetch(`${BASE}/nodes/`, { method: 'POST', body: JSON.stringify(payload) })
    const node: MeshNode = await res.json()
    applyNode(node, stamp)
    return node
  }

  async function updateNode(id: string, payload: NodeUpdate): Promise<MeshNode> {
    const stamp = ++clock
    const res = await nodeFetch(id, `/nodes/${id}`, stamp, { method: 'PATCH', body: JSON.stringify(payload) })
    const updated: MeshNode = await res.json()
    applyNode(updated, stamp)
    return updated
  }

  async function deleteNode(id: string) {
    try {
      await nodeFetch(id, `/nodes/${id}`, ++clock, { method: 'DELETE' })
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) return   // already gone
      throw err
    }
    removeNode(id, Infinity)   // ids are never reused, so nothing can bring it back
  }

  async function triggerCoverage(id: string) {
    const stamp = ++clock
    await nodeFetch(id, `/coverage/${id}/compute`, stamp, { method: 'POST' })
    noteCoverage(id, 'processing', stamp)
  }

  async function invalidateAndRecompute(id: string) {
    const stamp = ++clock
    await nodeFetch(id, `/coverage/${id}/invalidate_and_recompute`, stamp, { method: 'POST' })
    noteCoverage(id, 'processing', stamp)
  }

  async function recomputeAll(): Promise<{ nodes_queued: number }> {
    const stamp = ++clock
    const res = await authFetch(`${BASE}/coverage/recompute_all`, { method: 'POST' })
    const data = await res.json()
    for (const node of nodes.value) noteCoverage(node.id, 'processing', stamp)
    return data
  }

  async function fetchCoverageStatus(id: string) {
    const stamp = ++clock
    const res = await nodeFetch(id, `/coverage/${id}/status`, stamp, { signal: AbortSignal.timeout(10_000) })
    const data = await res.json()
    noteCoverage(id, effectiveStatus(data), stamp, data.computed_at ?? null)
  }

  function refreshNode(id: string, stamp: number) {
    nodeFetch(id, `/nodes/${id}`, stamp)
      .then(r => r.json())
      .then((n: MeshNode) => applyNode(n, stamp))
      .catch(() => {})
  }

  function applyCoverageSSE(id: string, status: string) {
    const stamp = ++clock
    noteCoverage(id, status, stamp)
    refreshNode(id, stamp)   // for the raster date and whether the result is outdated
  }

  function applySSEEvent(type: string, data: { id: string; name?: string | null }) {
    const stamp = ++clock
    // Also sent when a node becomes someone else's draft
    if (type === 'node_deleted') {
      removeNode(data.id, stamp)
      uiStore.forgetNodeName(data.id, data.name)
    } else if (type === 'node_created' || type === 'node_updated') {
      nodeStamps.set(data.id, stamp)
      refreshNode(data.id, stamp)
    }
  }

  return { nodes, hardware, loading, fetchNodes, fetchHardware, createNode, updateNode, deleteNode, triggerCoverage, invalidateAndRecompute, recomputeAll, fetchCoverageStatus, applySSEEvent, applyCoverageSSE }
})

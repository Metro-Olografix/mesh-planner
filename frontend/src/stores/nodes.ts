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

export const useNodesStore = defineStore('nodes', () => {
  const nodes = ref<MeshNode[]>([])
  const hardware = ref<HardwareProfile[]>([])
  const loading = ref(false)

  const uiStore = useUIStore()

  // Requests and events are stamped from one counter, so that a late response
  // never overrides something newer: an event, a node list or another response.
  let clock = 0
  let listStamp = 0                                    // request stamp of the current node list
  const nodeStamps = new Map<string, number>()         // id → last event or applied response
  const coverageStamps = new Map<string, number>()     // id → last coverage status change
  const rasterVersions = ref<Record<string, number>>({})   // id → changes with every new raster

  function isCurrent(id: string, stamp: number) {
    return Math.max(nodeStamps.get(id) ?? 0, listStamp) <= stamp
  }

  function newRaster(id: string) {
    rasterVersions.value[id] = (rasterVersions.value[id] ?? 0) + 1
  }

  /** Keep a coverage status newer than the request that returned the node. */
  function mergeCoverage(node: MeshNode, stamp: number): MeshNode {
    const known = nodes.value.find(n => n.id === node.id)
    if (!known) return node
    if ((coverageStamps.get(node.id) ?? 0) > stamp) return { ...node, coverage_status: known.coverage_status }
    if (node.coverage_status === 'completed' && known.coverage_status !== 'completed') newRaster(node.id)
    return node
  }

  function setCoverageStatus(id: string, status: string, stamp: number) {
    if ((coverageStamps.get(id) ?? 0) > stamp) return
    coverageStamps.set(id, stamp)
    const node = nodes.value.find(n => n.id === id)
    if (!node) return
    if (status === 'completed' && node.coverage_status !== 'completed') newRaster(id)
    node.coverage_status = status
  }

  function applyNode(node: MeshNode, stamp: number) {
    if (!isCurrent(node.id, stamp)) return
    const merged = mergeCoverage(node, stamp)
    nodeStamps.set(node.id, ++clock)
    const idx = nodes.value.findIndex(n => n.id === node.id)
    if (idx !== -1) nodes.value[idx] = merged
    else nodes.value.unshift(merged)
  }

  function removeNode(id: string) {
    nodeStamps.set(id, ++clock)
    nodes.value = nodes.value.filter(n => n.id !== id)
  }

  /** Request about one node: a 404 means it is gone, or no longer visible to this user. */
  async function nodeFetch(id: string, path: string, stamp: number, opts: RequestInit = {}) {
    try {
      return await authFetch(`${BASE}${path}`, opts)
    } catch (err) {
      if (err instanceof ApiError && err.status === 404 && isCurrent(id, stamp)) {
        removeNode(id)
        uiStore.forgetNodeName(id)
      }
      throw err
    }
  }

  let latestListRequest = 0

  async function fetchNodes() {
    const stamp = latestListRequest = ++clock
    loading.value = nodes.value.length === 0
    try {
      const res = await authFetch(`${BASE}/nodes/`)
      const list: MeshNode[] = await res.json()
      if (stamp !== latestListRequest) return
      const listed = new Set(list.map(n => n.id))
      const newer = nodes.value.filter(n => !isCurrent(n.id, stamp))
      for (const n of nodes.value) {
        if (isCurrent(n.id, stamp) && !listed.has(n.id)) uiStore.forgetNodeName(n.id)
      }
      nodes.value = [
        ...newer,
        ...list.filter(n => isCurrent(n.id, stamp)).map(n => mergeCoverage(n, stamp)),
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
    removeNode(id)
  }

  async function triggerCoverage(id: string) {
    const stamp = ++clock
    await nodeFetch(id, `/coverage/${id}/compute`, stamp, { method: 'POST' })
    setCoverageStatus(id, 'processing', stamp)
  }

  async function invalidateAndRecompute(id: string) {
    const stamp = ++clock
    await nodeFetch(id, `/coverage/${id}/invalidate_and_recompute`, stamp, { method: 'POST' })
    setCoverageStatus(id, 'processing', stamp)
  }

  async function recomputeAll(): Promise<{ nodes_queued: number }> {
    const stamp = ++clock
    const res = await authFetch(`${BASE}/coverage/recompute_all`, { method: 'POST' })
    const data = await res.json()
    for (const node of nodes.value) setCoverageStatus(node.id, 'processing', stamp)
    return data
  }

  async function fetchCoverageStatus(id: string): Promise<{ status: string; invalidated?: boolean }> {
    const stamp = ++clock
    const res = await nodeFetch(id, `/coverage/${id}/status`, stamp, { signal: AbortSignal.timeout(10_000) })
    const data = await res.json()
    setCoverageStatus(id, data.status === 'completed' && data.invalidated ? 'invalidated' : data.status, stamp)
    return data
  }

  function applyCoverageSSE(id: string, status: string) {
    // Sent at the end of a run: the raster is new even if the status was completed already
    const known = nodes.value.find(n => n.id === id)
    if (status === 'completed' && known?.coverage_status === 'completed') newRaster(id)
    setCoverageStatus(id, status, ++clock)
  }

  function applySSEEvent(type: string, data: { id: string; name?: string | null }) {
    // Also sent when a node becomes someone else's draft
    if (type === 'node_deleted') {
      removeNode(data.id)
      uiStore.forgetNodeName(data.id, data.name)
    } else if (type === 'node_created' || type === 'node_updated') {
      const stamp = ++clock
      nodeStamps.set(data.id, stamp)
      nodeFetch(data.id, `/nodes/${data.id}`, stamp)
        .then(r => r.json())
        .then((n: MeshNode) => applyNode(n, stamp))
        .catch(() => {})
    }
  }

  return { nodes, hardware, loading, rasterVersions, fetchNodes, fetchHardware, createNode, updateNode, deleteNode, triggerCoverage, invalidateAndRecompute, recomputeAll, fetchCoverageStatus, applySSEEvent, applyCoverageSSE }
})

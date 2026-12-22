import { defineStore } from 'pinia'
import { ref } from 'vue'
import type { HardwareProfile, MeshNode, NodeCreate, NodeUpdate } from '../types'
import { getAccessToken } from '../auth'

const BASE = '/api'

async function authFetch(url: string, opts: RequestInit = {}) {
  const token = await getAccessToken()
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(opts.headers as Record<string, string> ?? {}),
  }
  if (token) headers['Authorization'] = `Bearer ${token}`
  const res = await fetch(url, { ...opts, headers })
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`)
  return res
}

export const useNodesStore = defineStore('nodes', () => {
  const nodes = ref<MeshNode[]>([])
  const hardware = ref<HardwareProfile[]>([])
  const loading = ref(false)

  const sseVersions = new Map<string, number>()   // id → latest SSE event, to drop stale fetches

  function upsertNode(node: MeshNode) {
    const idx = nodes.value.findIndex(n => n.id === node.id)
    if (idx !== -1) nodes.value[idx] = node
    else nodes.value.unshift(node)
  }

  function removeNode(id: string) {
    nodes.value = nodes.value.filter(n => n.id !== id)
  }

  async function fetchNodes() {
    loading.value = true
    try {
      const res = await authFetch(`${BASE}/nodes/`)
      nodes.value = await res.json()
    } finally {
      loading.value = false
    }
  }

  async function fetchHardware() {
    const res = await authFetch(`${BASE}/hardware/`)
    hardware.value = await res.json()
  }

  async function createNode(payload: NodeCreate): Promise<MeshNode> {
    const res = await authFetch(`${BASE}/nodes/`, { method: 'POST', body: JSON.stringify(payload) })
    const node: MeshNode = await res.json()
    upsertNode(node)   // the SSE event may have added it already
    return node
  }

  async function updateNode(id: string, payload: NodeUpdate): Promise<MeshNode> {
    const res = await authFetch(`${BASE}/nodes/${id}`, { method: 'PATCH', body: JSON.stringify(payload) })
    const updated: MeshNode = await res.json()
    const idx = nodes.value.findIndex(n => n.id === id)
    if (idx !== -1) nodes.value[idx] = updated
    return updated
  }

  async function deleteNode(id: string) {
    await authFetch(`${BASE}/nodes/${id}`, { method: 'DELETE' })
    removeNode(id)
  }

  async function triggerCoverage(id: string) {
    await authFetch(`${BASE}/coverage/${id}/compute`, { method: 'POST' })
    const node = nodes.value.find(n => n.id === id)
    if (node) node.coverage_status = 'processing'
  }

  async function invalidateAndRecompute(id: string) {
    await authFetch(`${BASE}/coverage/${id}/invalidate_and_recompute`, { method: 'POST' })
    const node = nodes.value.find(n => n.id === id)
    if (node) node.coverage_status = 'processing'
  }

  async function recomputeAll(): Promise<{ nodes_queued: number }> {
    const res = await authFetch(`${BASE}/coverage/recompute_all`, { method: 'POST' })
    const data = await res.json()
    for (const node of nodes.value) {
      node.coverage_status = 'processing'
    }
    return data
  }

  async function fetchCoverageStatus(id: string): Promise<string> {
    const res = await authFetch(`${BASE}/coverage/${id}/status`)
    const data = await res.json()
    // While a run is queued the previous result is still there, marked as invalidated
    const status = data.status === 'completed' && data.invalidated ? 'invalidated' : data.status
    const node = nodes.value.find(n => n.id === id)
    if (node) node.coverage_status = status
    return status
  }

  function applyCoverageSSE(id: string, status: string) {
    const node = nodes.value.find(n => n.id === id)
    if (node) node.coverage_status = status
  }

  function applySSEEvent(type: string, data: { id: string }) {
    const version = (sseVersions.get(data.id) ?? 0) + 1
    sseVersions.set(data.id, version)
    const isLatest = () => sseVersions.get(data.id) === version
    // Also sent when a node becomes someone else's draft
    if (type === 'node_deleted') {
      removeNode(data.id)
    } else if (type === 'node_created' || type === 'node_updated') {
      authFetch(`${BASE}/nodes/${data.id}`)
        .then(r => r.json())
        .then((n: MeshNode) => { if (isLatest()) upsertNode(n) })
        .catch((err: Error) => {
          // No longer visible to this user
          if (isLatest() && err.message.startsWith('404')) removeNode(data.id)
        })
    }
  }

  return { nodes, hardware, loading, fetchNodes, fetchHardware, createNode, updateNode, deleteNode, triggerCoverage, invalidateAndRecompute, recomputeAll, fetchCoverageStatus, applySSEEvent, applyCoverageSSE }
})

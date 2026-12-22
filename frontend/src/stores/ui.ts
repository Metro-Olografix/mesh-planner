import { defineStore } from 'pinia'
import { ref } from 'vue'
import type { ActivityEvent, CoverageJob, JobStatus, Toast, ToastType } from '../types'

export const useUIStore = defineStore('ui', () => {
  const sidebarTab = ref<'nodes' | 'path' | 'activity' | 'jobs'>('nodes')
  const editingNodeId = ref<string | null>(null)
  const showNodeForm = ref(false)
  const activity = ref<ActivityEvent[]>([])
  const jobs = ref<CoverageJob[]>([])
  const toasts = ref<Toast[]>([])
  const privacyMode = ref(false)
  const privacyLocked = ref(false)
  let toastId = 0

  function togglePrivacy() {
    if (privacyLocked.value) return
    privacyMode.value = !privacyMode.value
  }

  function pushActivity(event: ActivityEvent) {
    activity.value.unshift(event)
    if (activity.value.length > 50) activity.value.pop()
  }

  /** Hide a node's name in past activity, except where it is the given public name. */
  function forgetNodeName(nodeId: string, publicName?: string | null) {
    for (const event of activity.value) {
      if (event.data.id === nodeId && event.data.name !== publicName) event.data.name = ''
    }
  }

  function upsertJob(nodeId: string, nodeName: string, status: JobStatus) {
    const existing = jobs.value.find(j => j.nodeId === nodeId)
    if (existing) {
      existing.status = status
      if (status === 'completed' || status === 'failed') {
        existing.finishedAt = new Date()
      }
    } else {
      jobs.value.unshift({
        nodeId,
        nodeName,
        status,
        startedAt: new Date(),
        finishedAt: null,
      })
      // Keep only last 50
      if (jobs.value.length > 50) jobs.value.pop()
    }
  }

  function removeJob(nodeId: string) {
    jobs.value = jobs.value.filter(j => j.nodeId !== nodeId)
  }

  function showToast(message: string, type: ToastType = 'info') {
    const id = ++toastId
    toasts.value.push({ id, message, type })
    setTimeout(() => {
      toasts.value = toasts.value.filter(t => t.id !== id)
    }, 5000)
  }

  function dismissToast(id: number) {
    toasts.value = toasts.value.filter(t => t.id !== id)
  }

  return { sidebarTab, editingNodeId, showNodeForm, activity, jobs, toasts, privacyMode, privacyLocked, pushActivity, forgetNodeName, upsertJob, removeJob, showToast, dismissToast, togglePrivacy }
})

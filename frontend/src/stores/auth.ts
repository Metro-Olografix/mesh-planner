import { defineStore } from 'pinia'
import { ref, computed, triggerRef } from 'vue'
import { type User } from 'oidc-client-ts'
import { getUser, logout as authLogout, onTokenExpired, onUserLoaded, isPublicAccessEnabled } from '../auth'

export const useAuthStore = defineStore('auth', () => {
  const user = ref<User | null>(null)

  const isAuthenticated = computed(() => !!user.value && !user.value.expired)
  const isReadOnly = computed(() => isPublicAccessEnabled() && !isAuthenticated.value)
  const username = computed(
    () =>
      user.value?.profile?.preferred_username ??
      (user.value?.profile as any)?.name ??
      user.value?.profile?.email ??
      'Unknown'
  )

  async function init() {
    user.value = await getUser()
  }

  function setUser(u: User) {
    user.value = u
  }

  async function logout() {
    await authLogout()
    user.value = null
  }

  onUserLoaded(setUser)   // also when the token is renewed
  // "expired" depends on the time, so tell the computed values above to check it again
  onTokenExpired(() => { if (isPublicAccessEnabled()) triggerRef(user) })

  return { user, isAuthenticated, isReadOnly, username, init, setUser, logout }
})

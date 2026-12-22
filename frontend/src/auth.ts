/**
 * Generic OIDC authentication using the PKCE flow via oidc-client-ts.
 *
 * Call initAuth() once before mounting the app. It fetches /api/config from
 * the backend so no VITE_* build args are needed. Works with any OIDC-compliant
 * provider (Zitadel, Keycloak, Auth0, Okta, etc.).
 */
import { UserManager, WebStorageStateStore, type User } from 'oidc-client-ts'

let _userManager: UserManager | null = null
let _publicAccess = false
let _customLogo = false
let _customFavicon = false

function getUserManager(): UserManager {
  if (!_userManager) throw new Error('Auth not initialized — call initAuth() first.')
  return _userManager
}

export function isPublicAccessEnabled(): boolean { return _publicAccess }
export function hasCustomLogo(): boolean { return _customLogo }
export function hasCustomFavicon(): boolean { return _customFavicon }

export async function initAuth(): Promise<void> {
  const res = await fetch('/api/config')
  if (!res.ok) throw new Error(`Failed to fetch auth config: ${res.status}`)
  const { oidcAuthority, oidcClientId, publicAccess, customLogo, customFavicon } = await res.json()
  _publicAccess = publicAccess ?? false
  _customLogo = customLogo ?? false
  _customFavicon = customFavicon ?? false
  _userManager = new UserManager({
    authority: oidcAuthority,
    client_id: oidcClientId,
    redirect_uri: `${window.location.origin}/callback`,
    post_logout_redirect_uri: window.location.origin,
    response_type: 'code',
    scope: 'openid profile email',
    loadUserInfo: true,
    userStore: new WebStorageStateStore({ store: window.sessionStorage }),
  })
}

export async function getUser(): Promise<User | null> {
  return getUserManager().getUser()
}

export async function getAccessToken(): Promise<string | null> {
  const user = await getUserManager().getUser()
  // With public access, an expired session continues as a guest until it is renewed
  if (user?.expired && _publicAccess) return null
  return user?.access_token ?? null
}

/** Called after a login and whenever the token is renewed. Returns the unsubscribe function. */
export function onUserLoaded(cb: (user: User) => void): () => void {
  return getUserManager().events.addUserLoaded(cb)
}

/** Called when the token expires without having been renewed. */
export function onTokenExpired(cb: () => void): () => void {
  return getUserManager().events.addAccessTokenExpired(cb)
}

/** Called on logout. Returns the unsubscribe function. */
export function onUserUnloaded(cb: () => void): () => void {
  return getUserManager().events.addUserUnloaded(cb)
}

export async function login(): Promise<void> {
  await getUserManager().signinRedirect()
}

export async function handleCallback(): Promise<User> {
  return getUserManager().signinRedirectCallback()
}

export async function logout(): Promise<void> {
  await getUserManager().signoutRedirect()
}

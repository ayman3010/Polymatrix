import { useSyncExternalStore } from "react";
import { queryClient } from "@/lib/queryClient";

// Every localStorage key that belongs to the signed-in account.
// The bot list snapshot (bots-snapshot-v1 is the old, account-less form) goes too.
const SESSION_KEYS = [
  "access_token",
  "refresh_token",
  "wallet_address",
  "profile_wallet",
  "bots-snapshot-v1",
  "bots-snapshot-v2",
];

// Fired on every login, logout and expiry, so each mounted navbar and page reads the session again.
export const AUTH_CHANGED_EVENT = "auth:changed";

// Drop the data of every query, cancel the requests in flight, and fetch the shown queries again with the
// current token. clear() is not enough: a mounted list keeps its old data and does not fetch again.
function resetQueries() {
  queryClient.resetQueries().catch(() => {});
}

function announce() {
  window.dispatchEvent(new CustomEvent(AUTH_CHANGED_EVENT));
}

// A login or logout in another tab of the same app applies here too.
window.addEventListener("storage", (e) => {
  if (e.key !== null && e.key !== "access_token" && e.key !== "wallet_address") return;
  // A token refresh in the other tab replaces one token with another: same session.
  if (e.key === "access_token" && e.oldValue && e.newValue) return;
  resetQueries();
  if (!localStorage.getItem("access_token")) window.dispatchEvent(new CustomEvent("auth:expired"));
  announce();
});

function subscribe(onChange: () => void) {
  window.addEventListener(AUTH_CHANGED_EVENT, onChange);
  return () => window.removeEventListener(AUTH_CHANGED_EVENT, onChange);
}

/** True while a session is stored; re-renders on every login, logout and expiry. */
export function useSignedIn() {
  return useSyncExternalStore(subscribe, () => !!localStorage.getItem("access_token"));
}

/** Store a new login and drop everything cached for the previous account. */
export function saveSession(result: { access_token?: string; refresh_token?: string; wallet_address?: string | null }) {
  if (!result.access_token) return;
  SESSION_KEYS.forEach((key) => localStorage.removeItem(key));
  localStorage.setItem("access_token", result.access_token);
  if (result.refresh_token) localStorage.setItem("refresh_token", result.refresh_token);
  if (result.wallet_address) localStorage.setItem("wallet_address", result.wallet_address);
  // Query keys such as ["currentUser"] are not per account, and staleTime is Infinity.
  resetQueries();
  announce();
}

/** Log out: end both tokens on the server, and drop them and every cached query here at once. */
export function logout() {
  const accessToken = localStorage.getItem("access_token");
  const refreshToken = localStorage.getItem("refresh_token");
  clearSession();
  if (!accessToken && !refreshToken) return;
  fetch("/api/auth/logout", {
    method: "POST",
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...(accessToken ? { Authorization: `Bearer ${accessToken}` } : {}),
    },
    body: JSON.stringify({ refresh_token: refreshToken }),
  }).catch(console.error);
}

/** Drop the tokens and every cached query of the account, on this device only. */
export function clearSession() {
  SESSION_KEYS.forEach((key) => localStorage.removeItem(key));
  resetQueries();
  window.dispatchEvent(new CustomEvent("auth:expired"));
  announce();
}

let refreshing: Promise<string | null> | null = null;

/**
 * Get a new access token from the stored refresh token. Returns null when the refresh token is
 * rejected (the session is then cleared). Throws on a network or server error, so a server restart
 * does not log the user out.
 */
export function refreshAccessToken(): Promise<string | null> {
  if (refreshing) return refreshing;
  const refreshToken = localStorage.getItem("refresh_token");
  if (!refreshToken) return Promise.resolve(null);
  refreshing = (async () => {
    const res = await fetch("/api/auth/refresh", {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ refresh_token: refreshToken }),
    });
    if (res.status === 401 || res.status === 400) {
      // Another tab refreshed first (a refresh token works once): use the tokens it stored.
      const current = localStorage.getItem("refresh_token");
      return current && current !== refreshToken ? localStorage.getItem("access_token") : null;
    }
    if (!res.ok) throw new Error(`${res.status}: token refresh failed`);
    const data = await res.json();
    // A logout or a new login during the request wins over this answer.
    if (localStorage.getItem("refresh_token") !== refreshToken) return localStorage.getItem("access_token");
    localStorage.setItem("access_token", data.access_token);
    if (data.refresh_token) localStorage.setItem("refresh_token", data.refresh_token);
    return data.access_token as string;
  })().finally(() => {
    refreshing = null;
  });
  return refreshing;
}

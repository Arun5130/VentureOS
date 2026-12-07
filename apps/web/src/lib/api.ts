import createClient from "openapi-fetch";
import type { components, paths } from "./schema";

export type Model<K extends keyof components["schemas"]> = components["schemas"][K];
type Access = Model<"AccessResponse">;

export class ApiError extends Error {
  constructor(message: string, public readonly status: number, public readonly code?: string) { super(message); }
}

export async function checked<T>(result: { data?: T; error?: unknown; response: Response }): Promise<T> {
  if (result.response.ok) return result.data as T;
  const body = result.error as { error?: { message?: string; code?: string }; detail?: { msg: string }[] } | undefined;
  throw new ApiError(body?.error?.message ?? body?.detail?.[0]?.msg ?? "The request could not be completed.", result.response.status, body?.error?.code);
}

let access: Access | undefined;
let refreshFlight: Promise<Access | undefined> | undefined;
const authClient = createClient<paths>({ baseUrl: "/api", credentials: "same-origin" });
function csrfHeaders() {
  const raw = document.cookie.split("; ").find((part) => part.startsWith("ventureos_csrf="))?.slice("ventureos_csrf=".length);
  return raw ? { "X-CSRF-Token": decodeURIComponent(raw) } : undefined;
}

export function refresh() {
  if (refreshFlight) return refreshFlight;
  const headers = csrfHeaders();
  if (!headers) return Promise.resolve(undefined);
  refreshFlight = (async () => {
    const result = await authClient.POST("/auth/refresh", { headers });
    if ([401, 403].includes(result.response.status)) {
      access = undefined;
      return undefined;
    }
    access = await checked(result);
    return access;
  })().finally(() => { refreshFlight = undefined; });
  return refreshFlight;
}

export async function session() {
  return access ?? await refresh();
}

function authorized(request: Request, token?: string) {
  const headers = new Headers(request.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (headers.has("X-CSRF-Token")) {
    const current = csrfHeaders();
    if (current) headers.set("X-CSRF-Token", current["X-CSRF-Token"]);
  }
  return new Request(request, { headers });
}

export const api = createClient<paths>({
  baseUrl: "/api",
  credentials: "same-origin",
  fetch: async (request) => {
    const retriable = request.clone();
    const initial = access?.access_token;
    const response = await fetch(authorized(request, initial));
    if (response.status !== 401) return response;
    const updated = access?.access_token !== initial ? access : await refresh();
    if (updated) return fetch(authorized(retriable, updated.access_token));
    window.dispatchEvent(new Event("ventureos:session-ended"));
    return response;
  },
});

export const mutation = () => ({ header: { "Idempotency-Key": crypto.randomUUID() } });

export async function signIn({ platform_admin = false, ...credentials }: Omit<Model<"LoginBody">, "platform_admin"> & { platform_admin?: boolean }) {
  await refreshFlight;
  access = await checked(await authClient.POST("/auth/login", { body: { ...credentials, platform_admin } }));
  return access;
}

export async function signUp(body: Model<"SignupBody">) {
  await refreshFlight;
  access = await checked(await authClient.POST("/auth/signup", { body }));
  return access;
}

export async function switchTenant(tenant_id: string) {
  await refreshFlight;
  access = await checked(await api.POST("/auth/switch-tenant", { body: { tenant_id }, headers: csrfHeaders() }));
  return access;
}

export async function signOut() {
  await refreshFlight;
  const headers = csrfHeaders();
  if (headers) await checked(await authClient.POST("/auth/logout", { headers }));
  access = undefined;
}

export async function useLink(body: Model<"InviteConsumeBody"> | Model<"ResetConsumeBody">, signedIn = false) {
  return checked(await (signedIn ? api : authClient).POST("/auth/links/consume", { body }));
}

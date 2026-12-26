export async function api<T>(
  path: string,
  csrf?: string,
  body?: unknown,
  method = "POST",
  signal?: AbortSignal,
): Promise<T> {
  const r = await fetch("/api/web/" + path, {
    credentials: "same-origin",
    signal,
    cache: "no-store",
    ...(csrf
      ? {
          method,
          headers: { "Content-Type": "application/json", "X-CSRF": csrf },
          body: JSON.stringify(body),
        }
      : {}),
  });
  if (!r.ok) throw new Error(String(r.status));
  return r.json();
}

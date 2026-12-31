// fetchJson throws "<status>: <body>". Turn that into a cause and a next step for the reader.
export function describeError(error: unknown, subject = "the data"): string {
  const text = error instanceof Error ? error.message : String(error ?? "");
  const status = Number(text.match(/^(\d{3}):/)?.[1]);
  if (status === 400) return `The request for ${subject} is not valid. Check the address or the link.`;
  if (status === 401 || status === 403) return `Log in to see ${subject}.`;
  if (status === 404) return `No ${subject} found. Check the address or the link.`;
  if (status === 429) return `Too many requests for ${subject}. Wait a minute, then retry.`;
  if (status >= 500) return `Polymarket or the PolyMatrix server did not send ${subject}. Retry in a minute.`;
  if (/Failed to fetch|NetworkError|Load failed/i.test(text)) {
    return `The PolyMatrix server is not reachable. Check your connection, then retry.`;
  }
  return `Could not load ${subject}. Retry in a minute.`;
}

import { useRef } from "react";
import { useSearch } from "wouter";

/** Keep an inactive tab's query string while another Replay tab is showing. */
export function useCachedSearch(active: boolean) {
  const liveSearch = useSearch();
  const cachedSearch = useRef(active ? liveSearch : "");
  if (active) cachedSearch.current = liveSearch;
  return active ? liveSearch : cachedSearch.current;
}

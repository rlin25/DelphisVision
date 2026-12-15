"use client";
import { useEffect } from "react";
import { filterFromSearch, searchWithFilter, viewStore } from "./index";

/**
 * Keeps the filter in the address bar (?team=product, ?person=elena-rossi) so a filtered view can
 * be shared: reads it once on mount, then mirrors every change with replaceState. Only the query
 * changes, so the /delphisvision basePath and the path are left as they are.
 */
export function useFilterUrlSync(): void {
  useEffect(() => {
    const initial = filterFromSearch(window.location.search);
    if (initial) viewStore.getState().setFilter(initial);
    return viewStore.subscribe((s, prev) => {
      if (s.filter === prev.filter) return;
      const { pathname, search, hash } = window.location;
      const next = searchWithFilter(search, s.filter);
      if (next !== search) window.history.replaceState(window.history.state, "", `${pathname}${next}${hash}`);
    });
  }, []);
}

import { useCallback, useEffect, useRef, useState } from "react";
import { message } from "./api";

/** Load a resource and keep it fresh. Earlier data stays on screen while a refresh is in flight. */
export function usePoll<T>(
  key: string,
  load: (signal: AbortSignal) => Promise<T>,
  interval = 5000,
) {
  const [state, setState] = useState<{
    key: string;
    data?: T;
    error: string;
  }>({ key, error: "" });
  const [nonce, setNonce] = useState(0);
  const loader = useRef(load);
  loader.current = load;
  useEffect(() => {
    if (!key) return;
    const control = new AbortController();
    let timer: number | undefined;
    const run = async () => {
      if (document.hidden) {
        timer = window.setTimeout(run, 1000);
        return;
      }
      try {
        const data = await loader.current(control.signal);
        if (control.signal.aborted) return;
        setState({ key, data, error: "" });
      } catch (e) {
        if (control.signal.aborted) return;
        setState((s) => ({
          key,
          data: s.key === key ? s.data : undefined,
          error: message(e),
        }));
      }
      if (interval > 0) timer = window.setTimeout(run, interval);
    };
    void run();
    return () => {
      control.abort();
      window.clearTimeout(timer);
    };
  }, [key, nonce, interval]);
  const current =
    state.key === key ? state : { key, data: undefined, error: "" };
  return {
    data: current.data,
    error: current.error,
    loading: current.data === undefined && !current.error,
    reload: useCallback(() => setNonce((n) => n + 1), []),
  };
}

export type Route = { project: string; page: string; id: string };

function parseRoute(hash: string): Route {
  const [project = "", page = "", ...rest] = hash
    .replace(/^#\/?/, "")
    .split("/")
    .map((part) => {
      try {
        return decodeURIComponent(part);
      } catch {
        return part;
      }
    });
  return { project, page, id: rest.join("/") };
}

/** The address as it is now, which can be ahead of the route a render saw. */
export const currentRoute = () => parseRoute(location.hash);

// Every change of address, including one that later returns to the same page, and the end
// of the session that was browsing.
let moves = 0;

/**
 * Remember the visit a request was made from. A late reply may move the page only while
 * this still holds: leaving and coming back to the same address is a new visit, and signing
 * out ends every visit.
 */
export function here() {
  const asked = moves;
  return () => moves === asked;
}

export function routeHash(route: Route) {
  return (
    "#/" +
    [route.project, route.page, route.id]
      .filter((part, i) => part || i < 2)
      .map(encodeURIComponent)
      .join("/")
  );
}

export function useRoute() {
  const [route, setRoute] = useState(() => parseRoute(location.hash));
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    const sync = () => {
      moves += 1;
      setRoute(parseRoute(location.hash));
    };
    // Back and forward between entries pushed by navigate() arrive as popstate.
    window.addEventListener("hashchange", sync);
    window.addEventListener("popstate", sync);
    return () => {
      // The console is gone, as after signing out. Replies it was waiting for own no page.
      mounted.current = false;
      moves += 1;
      window.removeEventListener("hashchange", sync);
      window.removeEventListener("popstate", sync);
    };
  }, []);
  const navigate = useCallback((next: Partial<Route>, replace = false) => {
    if (!mounted.current) return;
    const now = parseRoute(location.hash);
    const target = routeHash({
      project: next.project ?? now.project,
      page: next.page ?? now.page,
      id: next.id ?? (next.page || next.project ? "" : now.id),
    });
    if (target === location.hash) return;
    if (replace) history.replaceState(null, "", target);
    else history.pushState(null, "", target);
    moves += 1;
    setRoute(parseRoute(target));
  }, []);
  return { route, navigate };
}

export type Theme = "system" | "light" | "dark";

export function useTheme() {
  const [theme, setTheme] = useState<Theme>(() => {
    const saved = localStorage.getItem("aios-theme");
    return saved === "light" || saved === "dark" ? saved : "system";
  });
  useEffect(() => {
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const apply = () => {
      document.documentElement.dataset.theme =
        theme === "system" ? (media.matches ? "dark" : "light") : theme;
    };
    apply();
    if (theme === "system") localStorage.removeItem("aios-theme");
    else localStorage.setItem("aios-theme", theme);
    media.addEventListener("change", apply);
    return () => media.removeEventListener("change", apply);
  }, [theme]);
  return { theme, setTheme };
}

/** Re-render on a timer so relative times and countdowns stay current. */
export function useNow(interval = 30000) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), interval);
    return () => window.clearInterval(timer);
  }, [interval]);
  return now;
}

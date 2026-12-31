import { Children, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { haptic, useIsPhone } from "@/lib/native";

const EASE = "250ms cubic-bezier(0.22, 0.61, 0.36, 1)";

// Phones: tab pages that follow the finger, like turning a page.
// - At rest only the shown page is in the layout, with no transform, so sticky and fixed parts work.
// - During a horizontal drag the shown page and its neighbour move 1:1 with the finger. The
//   neighbour is drawn in a box at the visible part of the screen, at its own last scroll position.
// - On release the pages snap to the nearest page, or to the next one after a fast flick.
//   The first and last pages resist (rubber band).
// - Each page keeps its scroll position. A page mounts the first time it is shown or next to the
//   shown page, and stays mounted.
// Desktop: only the active page renders, as before.
export default function SwipePages({
  index,
  onIndexChange,
  children,
  className,
  tabsId,
  keepMounted = false,
}: {
  index: number;
  onIndexChange: (next: number) => void;
  children: ReactNode;
  className?: string;
  /** id of the TabsList whose underline slides with the finger. */
  tabsId?: string;
  /** Mount every page from the start and keep the hidden ones (desktop too), for pages that keep their own state. */
  keepMounted?: boolean;
}) {
  const isPhone = useIsPhone();
  const pages = Children.toArray(children);
  const count = pages.length;
  const rootRef = useRef<HTMLDivElement>(null);
  const boxRefs = useRef<(HTMLDivElement | null)[]>([]);
  const innerRefs = useRef<(HTMLDivElement | null)[]>([]);
  const scrolls = useRef<Record<number, number>>({});
  const indexRef = useRef(index);
  const busy = useRef(false);
  const pendingReset = useRef<(() => void) | null>(null);
  const [mounted, setMounted] = useState<Set<number>>(() => new Set(keepMounted ? pages.map((_, i) => i) : [index]));

  // Mount the shown page and its neighbours, and keep them.
  useEffect(() => {
    setMounted((prev) => {
      const next = new Set(prev);
      [index - 1, index, index + 1].forEach((i) => i >= 0 && i < count && next.add(i));
      return next.size === prev.size ? prev : next;
    });
  }, [index, count]);

  // Top of the pages in page coordinates, and the scroll position a page opens at.
  const top = () => (rootRef.current ? rootRef.current.getBoundingClientRect().top + window.scrollY : 0);
  // Never above the current view of the page header: the tab bar stays where it is, and no empty band shows.
  const scrollFor = (i: number) => Math.max(scrolls.current[i] ?? 0, Math.min(window.scrollY, top()));

  // Remember the scroll position of the shown page.
  useEffect(() => {
    if (!isPhone) return;
    const onScroll = () => {
      if (!busy.current) scrolls.current[indexRef.current] = window.scrollY;
    };
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => window.removeEventListener("scroll", onScroll);
  }, [isPhone]);

  // A new page opens at its own last scroll position. After a swipe the drag styles are cleared in
  // the same frame, so the page does not jump.
  useLayoutEffect(() => {
    if (indexRef.current === index) return;
    if (isPhone) scrolls.current[indexRef.current] = window.scrollY;
    indexRef.current = index;
    pendingReset.current?.();
    pendingReset.current = null;
    if (isPhone) window.scrollTo(0, scrollFor(index));
  }, [index, isPhone]);

  // The tab underline: a 48px bar drawn over the tab list that moves between the tab names in step with the pages.
  const tabBar = (progress: number | null, animate = false) => {
    const list = tabsId ? document.getElementById(tabsId) : null;
    if (!list) return;
    const tabs = Array.from(list.querySelectorAll<HTMLElement>('[role="tab"]')).filter((t) => t.offsetWidth > 0);
    let bar = list.querySelector<HTMLElement>(":scope > .swipe-tab-bar");
    if (progress == null) {
      if (bar) {
        const done = bar;
        window.setTimeout(() => {
          done.remove();
          list.classList.remove("tab-swiping");
        }, 260);
      }
      return;
    }
    if (!bar) {
      bar = document.createElement("span");
      bar.className = "swipe-tab-bar";
      list.appendChild(bar);
    }
    list.classList.add("tab-swiping");
    const from = Math.floor(progress);
    const frac = progress - from;
    const a = tabs[Math.max(0, Math.min(tabs.length - 1, from))];
    const b = tabs[Math.max(0, Math.min(tabs.length - 1, from + 1))];
    if (!a || !b) return;
    const center = (t: HTMLElement) => t.offsetLeft + t.offsetWidth / 2;
    const x = center(a) + (center(b) - center(a)) * frac - 24;
    bar.style.transition = animate ? `transform ${EASE}` : "none";
    bar.style.transform = `translate3d(${x}px, 0, 0)`;
  };

  useEffect(() => {
    const root = rootRef.current;
    if (!isPhone || !root) return;
    const width = () => root.clientWidth || window.innerWidth;
    let drag: { x: number; y: number; t: number; axis: "x" | "y" | null; dx: number; shown: number[] } | null = null;

    // Draw a neighbour page in a box over the visible part of the screen, at its own scroll position.
    const showNeighbour = (i: number) => {
      const box = boxRefs.current[i];
      const inner = innerRefs.current[i];
      if (!box || !inner) return;
      const scrollY = window.scrollY;
      const boxTop = Math.max(0, scrollY - top());
      const visible = window.innerHeight - Math.max(0, top() - scrollY);
      Object.assign(box.style, {
        display: "block",
        position: "absolute",
        left: "0",
        right: "0",
        top: `${boxTop}px`,
        height: `${visible}px`,
        overflow: "hidden",
        pointerEvents: "none",
      });
      inner.style.transform = `translate3d(0, ${scrollY - scrollFor(i) - boxTop}px, 0)`;
    };
    const move = (dx: number, animate: boolean) => {
      if (!drag) return;
      const w = width();
      for (const i of drag.shown) {
        const box = boxRefs.current[i];
        if (!box) continue;
        box.style.transition = animate ? `transform ${EASE}` : "none";
        box.style.transform = `translate3d(${(i - index) * w + dx}px, 0, 0)`;
      }
    };
    const reset = (shown: number[]) => {
      for (const i of shown) {
        const box = boxRefs.current[i];
        const inner = innerRefs.current[i];
        if (box) box.removeAttribute("style");
        if (inner) inner.removeAttribute("style");
        if (box && i !== indexRef.current) box.style.display = "none";
      }
      busy.current = false;
    };

    const onStart = (e: TouchEvent) => {
      const t = e.touches[0];
      const target = e.target as HTMLElement;
      // Leave the left edge to the iOS back gesture, and charts and sideways rows to themselves.
      if (busy.current || e.touches.length > 1 || t.clientX < 24 || target.closest(".recharts-wrapper, [data-no-swipe], input, textarea, [class*='overflow-x']")) {
        drag = null;
        return;
      }
      scrolls.current[index] = window.scrollY;
      drag = { x: t.clientX, y: t.clientY, t: performance.now(), axis: null, dx: 0, shown: [] };
    };
    const onMove = (e: TouchEvent) => {
      const d = drag;
      if (!d) return;
      const t = e.touches[0];
      const dx = t.clientX - d.x;
      const dy = t.clientY - d.y;
      if (!d.axis) {
        if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return;
        // A thumb swipe arcs: a move counts as sideways unless it is clearly more vertical.
        d.axis = Math.abs(dx) >= Math.abs(dy) * 0.7 ? "x" : "y";
        if (d.axis === "x") {
          busy.current = true;
          d.shown = [index - 1, index, index + 1].filter((i) => i >= 0 && i < count && mounted.has(i));
          d.shown.filter((i) => i !== index).forEach(showNeighbour);
          // Clip sideways only, so the sticky tab bar and the neighbour box below the page still show.
          root.style.overflowX = CSS.supports("overflow-x", "clip") ? "clip" : "hidden";
        }
      }
      if (d.axis !== "x") return;
      e.preventDefault();
      // Rubber band past the first and last page.
      const atEdge = (index === 0 && dx > 0) || (index === count - 1 && dx < 0);
      d.dx = atEdge ? dx / 3 : dx;
      move(d.dx, false);
      tabBar(Math.max(0, Math.min(count - 1, index - d.dx / width())));
    };
    const onEnd = () => {
      const d = drag;
      if (!d || d.axis !== "x") {
        drag = null;
        return;
      }
      const velocity = d.dx / Math.max(1, performance.now() - d.t); // px per ms
      const far = Math.abs(d.dx) > width() * 0.35;
      const flick = Math.abs(velocity) > 0.5 && Math.abs(d.dx) > 30;
      const step = far || flick ? (d.dx < 0 ? 1 : -1) : 0;
      const next = Math.min(count - 1, Math.max(0, index + step));
      tabBar(next, true);
      tabBar(null);
      move((index - next) * width(), true);
      const shown = d.shown;
      drag = null;
      window.setTimeout(() => {
        root.style.overflowX = "";
        if (next !== index) {
          haptic();
          // The new page opens where the finger left it.
          scrolls.current[next] = scrollFor(next);
          pendingReset.current = () => reset(shown);
          onIndexChange(next);
        } else {
          reset(shown);
        }
      }, 260);
    };

    root.addEventListener("touchstart", onStart, { passive: true });
    root.addEventListener("touchmove", onMove, { passive: false });
    root.addEventListener("touchend", onEnd);
    root.addEventListener("touchcancel", onEnd);
    return () => {
      root.removeEventListener("touchstart", onStart);
      root.removeEventListener("touchmove", onMove);
      root.removeEventListener("touchend", onEnd);
      root.removeEventListener("touchcancel", onEnd);
    };
  }, [isPhone, index, count, onIndexChange, mounted]);

  if (!isPhone) {
    if (!keepMounted) return <div className={className}>{pages[index]}</div>;
    return (
      <div className={className}>
        {pages.map((page, i) => (
          <div key={i} hidden={i !== index}>
            {page}
          </div>
        ))}
      </div>
    );
  }

  return (
    <div ref={rootRef} className={`relative swipe-track ${className ?? ""}`}>
      {pages.map((page, i) => (
        <div
          key={i}
          ref={(el) => (boxRefs.current[i] = el)}
          style={i === index ? undefined : { display: "none" }}
          aria-hidden={i !== index}
        >
          <div ref={(el) => (innerRefs.current[i] = el)}>{mounted.has(i) ? page : null}</div>
        </div>
      ))}
    </div>
  );
}

import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Loader2 } from "lucide-react";
import { haptic, useIsPhone } from "@/lib/native";

const TRIGGER_PX = 70;
const MAX_PX = 110;

// Phones: pull down at the top of a feed to refetch every query on the page.
export default function PullToRefresh() {
  const isPhone = useIsPhone();
  const queryClient = useQueryClient();
  const [pull, setPull] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const start = useRef<number | null>(null);
  const startX = useRef(0);
  const decided = useRef(false);
  const armed = useRef(false);

  useEffect(() => {
    if (!isPhone) return;
    const onStart = (e: TouchEvent) => {
      start.current = window.scrollY <= 0 && !refreshing ? e.touches[0].clientY : null;
      startX.current = e.touches[0].clientX;
      decided.current = false;
      armed.current = false;
    };
    const onMove = (e: TouchEvent) => {
      if (start.current == null) return;
      const dy = e.touches[0].clientY - start.current;
      // Only a clear downward pull counts; a sideways or diagonal move is a page swipe.
      if (!decided.current) {
        const dx = e.touches[0].clientX - startX.current;
        if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return;
        decided.current = true;
        if (Math.abs(dx) * 1.5 > Math.abs(dy)) {
          start.current = null;
          return;
        }
      }
      if (dy <= 0 || window.scrollY > 0) {
        setPull(0);
        return;
      }
      const next = Math.min(MAX_PX, dy * 0.5);
      setPull(next);
      if (next >= TRIGGER_PX && !armed.current) {
        armed.current = true;
        haptic();
      } else if (next < TRIGGER_PX) {
        armed.current = false;
      }
    };
    const onEnd = () => {
      if (start.current == null) return;
      start.current = null;
      if (armed.current) {
        setRefreshing(true);
        setPull(TRIGGER_PX * 0.6);
        // If the Mac server restarted and the page lost it, a fresh load is the way back.
        fetch("/", { method: "HEAD", cache: "no-store" })
          .then((res) => {
            if (!res.ok) throw new Error("server");
            return queryClient.refetchQueries({ type: "active" });
          })
          .catch(() => window.location.reload())
          .finally(() => {
            setRefreshing(false);
            setPull(0);
          });
      } else {
        setPull(0);
      }
    };
    window.addEventListener("touchstart", onStart, { passive: true });
    window.addEventListener("touchmove", onMove, { passive: true });
    window.addEventListener("touchend", onEnd);
    return () => {
      window.removeEventListener("touchstart", onStart);
      window.removeEventListener("touchmove", onMove);
      window.removeEventListener("touchend", onEnd);
    };
  }, [isPhone, queryClient, refreshing]);

  if (!isPhone || (pull === 0 && !refreshing)) return null;
  return (
    <div
      className="fixed inset-x-0 z-40 flex justify-center pointer-events-none"
      style={{ top: `calc(3rem + env(safe-area-inset-top) + ${Math.max(0, pull - 28)}px)` }}
      aria-hidden
    >
      <div className="h-8 w-8 rounded-full bg-card border border-border shadow flex items-center justify-center">
        <Loader2
          className={`h-4 w-4 text-muted-foreground ${refreshing ? "animate-spin" : ""}`}
          style={refreshing ? undefined : { transform: `rotate(${(pull / TRIGGER_PX) * 270}deg)` }}
        />
      </div>
    </div>
  );
}

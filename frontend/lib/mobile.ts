"use client";

import { useEffect, useState } from "react";

/**
 * Phone support. The desktop layout is the default; everything for phones is
 * applied only below this width (Tailwind's `max-md:` variant uses the same
 * breakpoint) or only for touch input, so computers see no change.
 */
export const MOBILE_QUERY = "(max-width: 767px)";
/** A finger rather than a mouse (phones and tablets). */
export const TOUCH_QUERY = "(pointer: coarse)";

export function isMobile(): boolean {
  return typeof window !== "undefined" && window.matchMedia(MOBILE_QUERY).matches;
}

export function useMedia(query: string): boolean {
  const [matches, setMatches] = useState(false);
  useEffect(() => {
    const media = window.matchMedia(query);
    const sync = () => setMatches(media.matches);
    sync();
    media.addEventListener("change", sync);
    return () => media.removeEventListener("change", sync);
  }, [query]);
  return matches;
}

export const useIsMobile = () => useMedia(MOBILE_QUERY);
export const useIsTouch = () => useMedia(TOUCH_QUERY);

/**
 * Double-tap for touch screens, where a double-click is not always reported.
 * Keep one per component (in a ref) and call it from ``onPointerUp`` with the
 * tapped item's key: ``action`` runs on the second quick tap on the same item.
 * Mouse and pen input are ignored (they have double-click).
 */
export function createDoubleTap() {
  let last = { key: "", time: 0, x: 0, y: 0 };
  return (key: string, event: React.PointerEvent, action: () => void) => {
    if (event.pointerType !== "touch") return;
    const near = Math.abs(event.clientX - last.x) < 24 && Math.abs(event.clientY - last.y) < 24;
    if (last.key === key && event.timeStamp - last.time < 350 && near) {
      last = { key: "", time: 0, x: 0, y: 0 };
      action();
      return;
    }
    last = { key, time: event.timeStamp, x: event.clientX, y: event.clientY };
  };
}

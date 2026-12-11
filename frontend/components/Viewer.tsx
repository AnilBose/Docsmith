"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { PDFDocumentProxy } from "pdfjs-dist";
import { api } from "@/lib/api";
import { useIsMobile } from "@/lib/mobile";
import { loadDocument } from "@/lib/pdf";
import { useEditor } from "@/lib/store";
import PageView from "./PageView";

const GAP = 18;

/**
 * The scrolling workspace.
 *
 * Pages are laid out at their true size so the scrollbar is accurate from the
 * first frame, but only pages near the viewport are rasterised. That keeps a
 * 500-page document responsive without a virtual-list library.
 */
export default function Viewer() {
  const doc = useEditor((s) => s.doc);
  const zoom = useEditor((s) => s.zoom);
  const zoomMode = useEditor((s) => s.zoomMode);
  const viewMode = useEditor((s) => s.viewMode);
  const readingMode = useEditor((s) => s.readingMode);
  const currentPage = useEditor((s) => s.currentPage);
  const setZoom = useEditor((s) => s.setZoom);
  const setPage = useEditor((s) => s.setPage);

  const scrollRef = useRef<HTMLDivElement>(null);
  const [pdf, setPdf] = useState<PDFDocumentProxy | null>(null);
  const [viewportWidth, setViewportWidth] = useState(900);
  const [viewportHeight, setViewportHeight] = useState(700);
  const [range, setRange] = useState<[number, number]>([0, 3]);
  const programmaticScroll = useRef(false);
  /** The current page changed because the reader scrolled (not because they picked a page). */
  const pageFromScroll = useRef(false);
  const inScrollEvent = useRef(false);
  const mobile = useIsMobile();
  // Two-finger pinch on a touch screen: where it started, to keep that spot under the fingers.
  const pinch = useRef<{ distance: number; zoom: number; contentX: number; contentY: number } | null>(null);
  const pinchPoint = useRef<{ x: number; y: number } | null>(null);

  /* ------------------------------------------------------- load the bytes */
  useEffect(() => {
    if (!doc) {
      setPdf(null);
      return;
    }
    let cancelled = false;
    let handle: PDFDocumentProxy | null = null;

    (async () => {
      try {
        const loaded = await loadDocument(api.fileUrl(doc.id, doc.version));
        if (cancelled) {
          void loaded.destroy();
          return;
        }
        handle = loaded;
        setPdf(loaded);
      } catch {
        if (!cancelled) setPdf(null);
      }
    })();

    return () => {
      cancelled = true;
      // Destroying on the next tick avoids racing an in-flight page render.
      setTimeout(() => void handle?.destroy(), 0);
    };
  }, [doc?.id, doc?.version]);

  /* ------------------------------------------------------ viewport metrics */
  useLayoutEffect(() => {
    const element = scrollRef.current;
    if (!element) return;
    const observer = new ResizeObserver(() => {
      setViewportWidth(element.clientWidth);
      setViewportHeight(element.clientHeight);
    });
    observer.observe(element);
    setViewportWidth(element.clientWidth);
    setViewportHeight(element.clientHeight);
    return () => observer.disconnect();
  }, []);

  /* ---------------------------------------------------------- zoom fitting */
  useEffect(() => {
    if (!doc || zoomMode === "custom") return;
    const page = doc.pages[Math.min(currentPage, doc.pages.length - 1)];
    if (!page) return;

    // Matches the page margins below (narrower on a phone).
    const horizontalPadding = mobile ? 16 : 64;
    const verticalPadding = mobile ? 24 : 48;
    if (zoomMode === "fitWidth") {
      setZoom((viewportWidth - horizontalPadding) / page.width, "fitWidth");
    } else if (zoomMode === "fitPage") {
      setZoom(
        Math.min(
          (viewportWidth - horizontalPadding) / page.width,
          (viewportHeight - verticalPadding) / page.height,
        ),
        "fitPage",
      );
    } else if (zoomMode === "actual") {
      setZoom(1, "actual");
    }
  }, [doc, zoomMode, viewportWidth, viewportHeight, currentPage, setZoom, mobile]);

  /* --------------------------------------------------- page offsets & range */
  const offsets = useCallback(() => {
    if (!doc) return [] as number[];
    const out: number[] = [];
    let y = GAP;
    for (const page of doc.pages) {
      out.push(y);
      y += page.height * zoom + GAP;
    }
    return out;
  }, [doc, zoom]);

  const updateRange = useCallback(() => {
    const element = scrollRef.current;
    if (!element || !doc) return;
    const tops = offsets();
    const top = element.scrollTop;
    const bottom = top + element.clientHeight;

    let first = 0;
    let last = 0;
    for (let i = 0; i < tops.length; i += 1) {
      const pageTop = tops[i];
      const pageBottom = pageTop + doc.pages[i].height * zoom;
      if (pageBottom >= top - 200 && pageTop <= bottom + 200) {
        if (first === 0 && last === 0) first = i;
        last = i;
      }
    }
    setRange([Math.max(0, first - 1), Math.min(doc.pageCount - 1, last + 1)]);

    // On a phone only the reader's own scrolling moves the current page, so a
    // page just picked is not swapped back before the view gets there.
    if (!programmaticScroll.current && (!mobile || inScrollEvent.current)) {
      // Whichever page covers the middle of the viewport is "current".
      const middle = top + element.clientHeight / 2;
      let best = 0;
      for (let i = 0; i < tops.length; i += 1) {
        if (tops[i] <= middle) best = i;
      }
      if (best !== currentPage) {
        if (inScrollEvent.current) pageFromScroll.current = true;
        setPage(best);
      }
    }
  }, [doc, offsets, zoom, currentPage, setPage, mobile]);

  useEffect(() => {
    updateRange();
  }, [updateRange]);

  /* -------------------------------------------------- scroll to a new page */
  useEffect(() => {
    const element = scrollRef.current;
    if (!element || !doc || viewMode !== "continuous") return;
    const scrolled = pageFromScroll.current;
    pageFromScroll.current = false;
    if (mobile && scrolled) return;
    const tops = offsets();
    const target = tops[currentPage];
    if (target === undefined) return;
    // On a phone a page counts as shown only when it starts at the top of the
    // small screen; otherwise picking it would not appear to do anything.
    const visible = mobile
      ? Math.abs(target - GAP - element.scrollTop) < 24
      : target >= element.scrollTop - 8 && target <= element.scrollTop + element.clientHeight - 60;
    if (visible) return;

    programmaticScroll.current = true;
    element.scrollTo({ top: Math.max(target - GAP, 0), behavior: "smooth" });
    const timer = setTimeout(() => {
      programmaticScroll.current = false;
    }, 420);
    return () => clearTimeout(timer);
  }, [currentPage, doc, offsets, viewMode, mobile]);

  /* ------------------------------------------------- ctrl+wheel to zoom */
  useEffect(() => {
    const element = scrollRef.current;
    if (!element) return;
    const onWheel = (event: WheelEvent) => {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      const factor = event.deltaY < 0 ? 1.1 : 1 / 1.1;
      setZoom(useEditor.getState().zoom * factor, "custom");
    };
    element.addEventListener("wheel", onWheel, { passive: false });
    return () => element.removeEventListener("wheel", onWheel);
  }, [setZoom]);

  /* ------------------------------- touch: pinch to zoom, two fingers to pan */
  useEffect(() => {
    const element = scrollRef.current;
    if (!element) return;
    let frame = 0;
    const measure = (event: TouchEvent) => {
      const [a, b] = [event.touches[0], event.touches[1]];
      const box = element.getBoundingClientRect();
      return {
        distance: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY),
        x: (a.clientX + b.clientX) / 2 - box.left,
        y: (a.clientY + b.clientY) / 2 - box.top,
      };
    };
    const onStart = (event: TouchEvent) => {
      if (event.touches.length !== 2) return;
      const m = measure(event);
      pinch.current = {
        distance: Math.max(m.distance, 1),
        zoom: useEditor.getState().zoom,
        contentX: element.scrollLeft + m.x,
        contentY: element.scrollTop + m.y,
      };
      pinchPoint.current = { x: m.x, y: m.y };
    };
    const onMove = (event: TouchEvent) => {
      const start = pinch.current;
      if (!start || event.touches.length !== 2) return;
      event.preventDefault();          // the page zooms, not the whole app
      const m = measure(event);
      pinchPoint.current = { x: m.x, y: m.y };
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const next = Math.max(0.25, Math.min(start.zoom * (m.distance / start.distance), 6));
        if (Math.abs(next - useEditor.getState().zoom) > 0.005) setZoom(next, "custom");
        else panTo();
      });
    };
    const onEnd = (event: TouchEvent) => {
      if (event.touches.length < 2) pinch.current = null;
    };
    // iOS Safari pinches the whole page unless its own gesture events are stopped.
    const stopGesture = (event: Event) => event.preventDefault();
    element.addEventListener("touchstart", onStart, { passive: true });
    element.addEventListener("touchmove", onMove, { passive: false });
    element.addEventListener("touchend", onEnd);
    element.addEventListener("touchcancel", onEnd);
    element.addEventListener("gesturestart", stopGesture);
    return () => {
      cancelAnimationFrame(frame);
      element.removeEventListener("touchstart", onStart);
      element.removeEventListener("touchmove", onMove);
      element.removeEventListener("touchend", onEnd);
      element.removeEventListener("touchcancel", onEnd);
      element.removeEventListener("gesturestart", stopGesture);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [setZoom]);

  /** Keep the point that started the pinch under the fingers as they move and zoom. */
  function panTo() {
    const element = scrollRef.current;
    const start = pinch.current;
    const point = pinchPoint.current;
    if (!element || !start || !point) return;
    const ratio = useEditor.getState().zoom / start.zoom;
    element.scrollLeft = start.contentX * ratio - point.x;
    element.scrollTop = start.contentY * ratio - point.y;
  }

  useLayoutEffect(() => {
    if (pinch.current) panTo();
  }, [zoom]);

  if (!doc) return null;

  const readingClass =
    readingMode === "night" ? "reading-night" : readingMode === "reading" ? "reading-sepia" : "";

  const pagesToShow =
    viewMode === "continuous"
      ? doc.pages
      : viewMode === "single"
        ? doc.pages.slice(currentPage, currentPage + 1)
        : doc.pages.slice(
            Math.floor(currentPage / 2) * 2,
            Math.floor(currentPage / 2) * 2 + 2,
          );

  return (
    <div
      ref={scrollRef}
      onScroll={() => {
        inScrollEvent.current = true;
        updateRange();
        inScrollEvent.current = false;
      }}
      className={`relative flex-1 overflow-auto bg-canvas ${readingClass}`}
    >
      <div
        className={
          viewMode === "facing"
            ? "mx-auto flex w-fit flex-row items-start gap-4 px-8 py-5 max-md:px-2 max-md:py-3"
            : "mx-auto flex w-fit flex-col items-center gap-[18px] px-8 py-[18px] max-md:px-2"
        }
      >
        {pagesToShow.map((page) => {
          const inRange =
            viewMode !== "continuous" ||
            (page.index >= range[0] && page.index <= range[1]);
          return (
            <PageView
              key={`${page.index}-${doc.version}`}
              pdf={pdf}
              page={page.index}
              width={page.width}
              height={page.height}
              scale={zoom}
              visible={inRange}
            />
          );
        })}
      </div>
    </div>
  );
}

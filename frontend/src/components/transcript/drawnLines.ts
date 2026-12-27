/** On the transcript's scroll region while it holds only the first of its lines. */
const DRAWING = "data-drawing-lines";

/** The scroll region's marker, to spread on it. */
export const drawingLines = (drawing: boolean) => ({ [DRAWING]: drawing || undefined });

export const isDrawingLines = (region: HTMLElement) => region.hasAttribute(DRAWING);

// The jump each region is holding until its lines are all there.
const held = new WeakMap<HTMLElement, MutationObserver>();

/**
 * Runs a jump to somewhere in the transcript: at once when its target is on
 * the page, and otherwise once every line is. A long transcript draws its
 * first screens before the rest. The latest jump wins over one still held.
 */
export function jumpOnceDrawn(region: HTMLElement, targetDrawn: boolean, jump: () => void): void {
  held.get(region)?.disconnect();
  held.delete(region);
  if (targetDrawn || !isDrawingLines(region)) {
    jump();
    return;
  }
  const observer = new MutationObserver(() => {
    if (isDrawingLines(region)) return;
    observer.disconnect();
    held.delete(region);
    jump();
  });
  observer.observe(region, { attributeFilter: [DRAWING] });
  held.set(region, observer);
}

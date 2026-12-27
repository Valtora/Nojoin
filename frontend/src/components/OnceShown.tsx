import { useState, type ReactNode } from "react";

/**
 * Mounts its children the first time they are shown and keeps them mounted
 * after that: a panel nobody opens costs nothing, and one that has been open
 * keeps its drafts, scroll and focus while another tab is up.
 *
 * The tab panel around it stays on the page throughout, since its tab and the
 * tour point at it.
 */
export default function OnceShown({ shown, children }: { shown: boolean; children: ReactNode }) {
  const [mounted, setMounted] = useState(shown);
  if (shown && !mounted) setMounted(true);
  return mounted ? children : null;
}

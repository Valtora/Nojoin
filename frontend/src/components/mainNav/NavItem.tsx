import { ButtonBase } from '@/components/ui/nativeBases';
import React from "react";

interface NavItemProps {
  icon: React.ReactNode;
  label: string;
  /** A second line under the label. The name and the collapsed tooltip have both. */
  detail?: string;
  isActive?: boolean;
  onClick: () => void;
  collapsed: boolean;
  badge?: number;
  id?: string;
  /**
   * Sets an item that wants attention apart from the rest with a status tint.
   * The icon and the words say why, since the colour alone does not.
   */
  tone?: "info" | "warning";
  /** Marks a control outside the page list that takes the user off the page. */
  leavesPage?: boolean;
}

// Hover strengthens the outline and keeps the fill, which its text is read on.
const TONES = {
  info: "bg-status-info-bg text-status-info-fg ring-1 ring-inset ring-status-info-fg hover:ring-2",
  warning: "bg-status-warning-bg text-status-warning-fg ring-1 ring-inset ring-status-warning-fg hover:ring-2",
};

export default function NavItem({
  icon,
  label,
  detail,
  isActive,
  onClick,
  collapsed,
  badge,
  id,
  tone,
  leavesPage,
}: NavItemProps) {
  const colours = isActive
    ? "bg-rail-item-active text-rail-item-active-fg"
    : tone
      ? TONES[tone]
      : "text-rail-fg hover:bg-rail-item-hover";
  const name = detail ? `${label}: ${detail}` : label;
  return (
    <ButtonBase
      id={id}
      data-leaves-page={leavesPage || undefined}
      onClick={onClick}
      title={collapsed ? name : undefined}
      // The two lines would otherwise run together when read out.
      aria-label={detail ? name : undefined}
      className={`
        w-full flex items-center gap-3 px-3 py-2 rounded-lg transition-colors duration-150
        focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus-ring
        ${colours}
        ${collapsed ? "justify-center" : ""}
      `}
    >
      <span className="shrink-0">{icon}</span>
      {!collapsed && (
        <>
          <span className="flex min-w-0 flex-1 flex-col text-left text-sm font-medium">
            <span className="truncate">{label}</span>
            {detail && <span className="truncate text-xs">{detail}</span>}
          </span>
          {badge !== undefined && badge > 0 && (
            <span className="text-xs bg-status-neutral-bg text-status-neutral-fg px-1.5 py-0.5 rounded-pill">
              {badge}
            </span>
          )}
        </>
      )}
    </ButtonBase>
  );
}

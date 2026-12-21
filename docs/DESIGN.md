# Design System

The web client's tokens are CSS custom properties in
[frontend/src/app/tokens.css](../frontend/src/app/tokens.css), with optional palettes in
[palettes.css](../frontend/src/app/palettes.css). `globals.css` imports both, maps them to Tailwind
utilities in `@theme inline`, and holds the app-only furniture. Components reach the tokens through
those utilities and the [primitives](#primitives). The marketing site uses the same tokens; see
[The marketing site](#the-marketing-site).

## Default: the flat canon

Every resting surface is a solid fill with a 1px hairline border. There are no gradients, no
translucent glass and no `backdrop-filter`. The brand gradient appears only in the logo.

1. **Two surface levels.** The page, and one card on it. `--surface-inset` is for composite UI
   inside a card, such as meters and consoles. No card contains another card; see
   [Surface nesting](#surface-nesting).
2. **Light separates by shadow, dark by lightness.** `--surface-card-shadow` is a 4% shadow in
   light mode and a transparent zero shadow (`0 0 #0000`) in dark, which draws nothing.
3. **Floats are the exception.** Modals, dropdowns, popovers, tooltips and toasts use
   `--surface-float` and carry `--float-shadow` in both themes. In dark mode the float surface is
   lighter than a card, since a scrim cannot darken a page that is already dark. A float does not
   count as a third surface level.
4. **Affordance is colour.** A clickable card tints its background and strengthens its border on
   hover. Nothing lifts, and no hover state adds a shadow.
5. **Scrims are a plain dim** (`--scrim`, no blur). Sticky chrome is fully solid.
6. **Focus is a 2px `--focus-ring` outline** on every interactive element.
7. **Motion is quick and flat**: short transitions (0.15 to 0.3s), no bounce, reduced motion
   respected, and no transition that only animates a shadow.

## Themes

Light and dark are both first-class. Dark mode is class-based, so a user can override the
operating system preference:

```css
@custom-variant dark (&:where(.dark, .dark *));
```

Raw values sit on `:root` and are overridden on `.dark`, which declares only what changes.
`@theme inline` references them through `var()`, so every generated utility follows the theme.

**A component must not branch on the theme.** A `dark:` variant carrying a colour means a token
is missing. `dark:` stays legitimate for non-colour concerns, such as swapping an image, and for
`dark:prose-invert` on typography-plugin content.

**`color-scheme` is required on both themes** (`light` on `:root`, `dark` on `.dark`). The
browser draws native controls (a `<select>` popup, checkboxes, radios, range thumbs, date
pickers) and no selector reaches inside them, so without `color-scheme` they render light in
dark mode.

**The browser's own chrome continues the rail.** The root layout sets `theme-color` to
`--rail-bg` for the system's light or dark setting, so an installed app's title bar and a
phone's address bar run into the rail and the phone header below them. The app manifest
(`frontend/public/manifest.webmanifest`) takes the light `--rail-bg` as its theme colour and
the light `--background` as the window's colour before the page paints. These follow the
operating system, not the in-app **Theme**, palette or style, and `appManifest.test.tsx` fails
if they drift from `tokens.css`. The app icons in `frontend/public/assets/app-icons/` come from
the logo: run `node scripts/generate-app-icons.mjs` in `frontend/` again after the logo changes.

**A vendor's colours are overridden through the vendor's own selectors.** react-datepicker
colours its time column and popover arrow through long selectors, and a shorter override loses
to them, which left the time list white in dark mode. `globals.css` repeats the library's
selectors for those parts with tokens, so they win on order without `!important`, and
`datepickerTheme.test.ts` fails if the library colours a part that is not repeated.

### Appearance preferences

Theme, colour palette, style, corner style and density are per-browser preferences in
**Settings > Appearance**. `lib/appearance.ts` owns their allowed values and local storage keys.
`lib/theme-script.ts` applies the stored choice to `<html>` before first paint, and
`ThemeProvider` and `ViewportDensityProvider` keep it in sync afterwards. The script ships as an
uncompiled string, so it must stay plain JavaScript; `theme-script.test.ts` executes it.

| Preference | On `<html>` | Default |
| --- | --- | --- |
| Theme | `.dark` class | follows the system |
| Palette | `data-palette` = `graphite`, `classic`, `ultraviolet` or `marigold` | no attribute (the `:root` / `.dark` tokens) |
| Corner style | `data-corners` = `subtle` or `square` | Automatic: the style's corners (`STYLE_CORNERS`), which for Default is no attribute (rounded) |
| Density | `data-ui-density` = `comfortable`, `compact` or `dense` | resolved from the viewport (never `dense`) |
| Style | `data-style` = `default`, `classic` or `depth` | Default |

A new preference must keep the same property: its default leaves the product exactly as it looks
without the preference.

Corner style is the one preference that depends on another. Its default, **Automatic (matches
Style)**, stores no key and takes the corners from `STYLE_CORNERS` in `lib/appearance.ts`: Square
for Classic, Rounded for Default and Depth. An explicit Rounded, Subtle or Square is stored and
overrides it under every style. `resolveCornerStyle()` makes the decision and the pre-paint script
mirrors it. Before Automatic existed, Rounded was stored as no key, so a browser left on Rounded now
follows Style.

`nojoin-style` is validated by the same storage helpers as the other preferences; Default
removes the key. The pre-paint script prepares the validated style before first paint, and
`ThemeProvider` keeps the controls and root attribute in sync across tabs. Invalid or blocked
storage falls back to Default. These choices never reach server settings; an optional style
selected at runtime takes effect once its stylesheet is ready.

### Style

[styles.css](../frontend/src/app/styles.css), [depth-dark.css](../frontend/src/app/depth-dark.css),
[depth-gradient.css](../frontend/src/app/depth-gradient.css), followed by
[classic.css](../frontend/src/app/classic.css) are the app-only source files for optional chrome.
Next's configuration compiles them, in that order, through the existing PostCSS/Tailwind pipeline
into the generated, gitignored `public/styles/optional.css`. The initial build is awaited before
either `next build` or `next dev` can serve; npm's build and dev scripts use those same entry points.
Development watches these four sources and regenerates the asset atomically; reload the page to
see edits to optional chrome. The production image copies the generated asset with `public`.
The contrast audit continues to read the source files directly and needs no installed dependencies.

Default creates no optional stylesheet link and has none of these selectors in its cascade.
The validated pre-paint script and runtime share one plain-JavaScript loader: Classic and Depth
reuse one same-origin stylesheet, and returning to Default removes it immediately. On initial
navigation only, the link is configured with `blocking="render"` before insertion, with a temporary
root opacity guard for browsers without dynamic render blocking. The guard uses root opacity so
explicitly visible descendants cannot escape it. Load, cancellation and failure restore the previous
opacity. A 250 ms grace period lets fast loads show the chosen style without a Default flash,
while bounding how long a slow sheet can hide usable content. When the grace period expires,
the loader switches to Default and releases both guards, retaining the download so the selected
style takes effect when it arrives. An error removes the failed link and reveals Default at once.
At runtime, the current appearance stays visible while the sheet downloads, without render blocking
or an opacity guard. The new `data-style` is applied only on load. An error or ten-second timeout
removes the failed link, logs a warning and keeps the previous rendered style. The saved choice
remains selected and a later application can retry. A newer choice supersedes a pending choice;
obsolete callbacks cannot apply it. Switching between Classic and Depth with the sheet already
loaded is immediate. No server preference or CSP relaxation is involved.

Every optional rule also remains scoped to Classic or Depth. Style changes
shape and elevation and derives dark Depth's lighter fills and contrast support from the
palette. Palette supplies the colours, with Depth's contrast-support token swaps described below;
Corners owns radii, and Density owns workspace spacing.
The new Style row is the intentional addition to the Appearance page under every style.

- **Default** preserves the existing controls and surfaces.
- **Classic** uses the system UI font and regular-weight buttons and tabs.
  It uses a two-pixel bevel: a directional outer border and an inset inner facet on
  actions, fields and floats. Reading cards and panes omit the shaded outer facet to keep
  long passages quiet. Light mode mixes the dark facets towards the palette card fill at
  67% shade strength; dark mode keeps the palette control border as its lit identifying edge
  and mixes charcoal shade towards the card fill. Borderless and one-sided hosts paint both
  pixels inside their existing boxes. Enabled actions press in while active or toggled on;
  disabled and busy actions do not. Fine pointers get tighter vertical field padding; actions
  keep their own spacing, and field icon gutters and touch targets keep their existing dimensions.
  Classic brings **Square** corners while Corner style is Automatic.
- **Depth** gives inset, card, pane and floating surfaces increasing separation, with a slight
  lift for enabled action buttons and a supplemental focus halo. Transcript bubbles and speaker
  cards use Card elevation; the speaker panel, meeting tab strip and chat use Pane elevation.
  Fields and floating calendar headers are Inset; popovers and floating calendars are Float.
  The inline deadline calendar and its header stay transparent over their Inset container.
  In dark mode, raised surfaces mix their own palette fill towards the palette's lighter
  foreground tone in Oklab: Inset 0%, Card 3%, Pane 6% and Float 9%. Transparent surfaces keep
  their backdrop; speaker colours and danger fills stay flat. Neutral actions
  follow Card at rest, Pane during eligible hover and Inset while pressed. Dark shadows retain
  narrow inset highlights. Rows and individual tabs
  do not lift. Reduced motion disables the lift and its transitions. Dark action and danger
  labels use their palette hover text colours; control borders and disabled labels use the
  muted-icon token. Filled actions and selected calendar cells gain a local neutral perimeter,
  mixing the palette foreground at 75% with its page fill in sRGB. This resting edge is independent
  of the exterior keyboard-focus colour. These control borders also remain identifiable on the
  coloured person-merge pane.
  Light raised surfaces shade towards foreground at eased stops: Card 7%, Pane 10% and Float 12%,
  with a 1px highlight; nested inset panes stop at 7.5% to retain danger-text contrast. Dark raised
  surfaces carry a 5% foreground wash, with a 3.5% action accent on panes, fading to their own fill;
  primary buttons mix 3% towards their hover fill at the top. Fields and rails stay flat. Splitters
  continue the pane fill with an identifying grip. Decorative borders retain their palette values.

Depth strengthens the focus ring, control borders and placeholder/helper text where its shading
needs it for contrast. In light Depth, `--focus-ring` swaps to `--action-text-hover`,
`--control-border` to `--contrast-icon-muted`, `--control-placeholder` to `--contrast-helper`,
and `--action-text` to `--action-text-hover`. In dark Depth, `--control-placeholder`,
`--contrast-helper` and `--contrast-icon-muted` swap to `--contrast-muted`; `--control-border`
and `--control-disabled-fg` use `--contrast-icon-muted`, so they also resolve to `--contrast-muted`.
Dark `--action-text` and `--danger-text` use `--action-text-hover` and `--danger-text-hover`
respectively; the dark focus ring retains its palette token. Classic and Default do not make
these swaps and retain their palette values.

| Tokens | Readers |
| --- | --- |
| `--classic-outer-highlight`, `--classic-inner-highlight`, `--classic-outer-dark`, `--classic-inner-dark` | Classic directional borders and inner facets; light highlights are `#fff` / `#dfdfdf`, dark highlights are `--control-border` / `#3a3a3a` |
| `--classic-base-dark` | Light outer shade: mixes `--foreground` at 84% with `--surface-card`, then mixes that shade at 67% with `--surface-card`; inner shade mixes `#808080` at 67% with the card fill |
| `--style-raised-shadow`, `--style-sunken-shadow`, `--style-pressed-shadow`, `--style-etched-shadow` | Classic action chrome, text/custom fields, reading panes and card groups; Depth fields use its separate sunken recipe |
| `--classic-raised-borderless`, `--classic-sunken-borderless`, `--classic-reading-raised`, `--classic-reading-sunken` | Two inset pixels for Classic borderless controls/floats and quieter reading cards/panes, without changing geometry |
| `--style-elevation-1`, `--style-elevation-2`, `--style-elevation-3` | Depth Card/actions/bubbles, Pane/eligible hover, Float; Classic uses only its smaller float cast shadow |
| `--depth-mix-inset`, `--depth-mix-card`, `--depth-mix-pane`, `--depth-mix-float` | Dark Depth mixes eligible palette fills towards `--foreground` in Oklab at 0%, 3%, 6% and 9% respectively |
| `--depth-fill-base`, `--depth-role-mix` | Element-local palette fill and role strength; reset on each eligible host so nested surfaces keep their own fill |
| `--depth-light-card`, `--depth-light-pane`, `--depth-light-float`, `--depth-light-pane-inset` | Light gradient bottom strengths: 7%, 10%, 12% and 7.5%; host-local fill, shade and highlight preserve translucent backdrops |
| `--depth-gradient-light`, `--depth-gradient-shade`, `--depth-gradient-paint`, `--depth-gradient-pane-paint` | Dark foreground wash from 5% to 0%; pane top includes the palette action accent; five eased stops in Oklab |
| `--depth-split-fill` | Horizontal resize strip continues its upper pane's bottom colour; the grip uses the identifying control edge |
| `--depth-filled-edge` | Neutral palette mix: 75% `--foreground`, 25% `--surface-page` in sRGB; local inset identifying perimeter on dark Depth's filled actions and selected calendar cells, preserving all five Tailwind shadow/ring slots |
| `--style-focus-edge` → `--focus-ring`, `--style-glow-colour` | Exterior focus outline and Depth's supplemental halo |
| `--float-shadow` | Style float recipe, also consumed by vendor calendar popovers |

Effects use `data-ui-chrome="action"`, field markers and `data-ui-surface` roles. Native
checkboxes, radios, files and ranges retain their platform rendering, switches remain round,
and inverse tooltips retain their own colours. Shadow recipes compose with all five Tailwind
shadow and ring slots so selection and focus rings survive. Classic's 2px dotted exterior focus
outline and Depth's 2px solid outline use the effective focus token, including light Depth's
`--action-text-hover` swap; the glow is never the only
focus indicator. The contrast gate measures identifying edges and exterior focus at 3:1 on
their page, card, inset, float, rail and control backdrops; decorative bevels are supplemental.
It resolves Classic's nested palette mixes before measuring the rendered identifying facet and
audits Depth's effective role mixes, every gradient stop, independent nested stops, controls,
callouts and coloured merge pane in every palette. Each style has one recipe, selected
only through `data-style`; the dark Depth treatment follows `.dark` without a separate switch.

Components declare paint and interaction independently of their surface role:

| Marker | Contract |
| --- | --- |
| `data-ui-fill` | The current local fill: `card`, `inset`, `inset-translucent` (80% inset), `float`, `control`, `control-disabled`, `rail`, `action`, `danger`, `action-tint` or `status-*`; absence leaves the host unfilled |
| `data-ui-hover`, `data-ui-active`, `data-ui-disabled-fill` | The corresponding state fill, declared by the component recipe rather than inferred from Tailwind utilities |
| `data-ui-border="full"` | An existing complete border; absence selects Classic's inset borderless bevel |
| `data-ui-reading="pane"` or `"bubble"` | Depth-only reading hosts, including the speaker panel, meeting tab strip and transcript bubbles; these do not gain Classic surface bevels |
| `data-ui-resize-group`, `data-ui-resize-handle`, `data-ui-resize-grip` | Resize direction, handle and identifying grip, without depending on vendor IDs or child tag names |
| `data-ui-side-tab` | Stable side-panel identity; the existing `aria-selected` state chooses the adjoining notes strip fill |
| `data-ui-tooltip` | Excludes inverse tooltips from ordinary surface treatment |

Markers belong on the actual fill owner, including conditional variants. They do not parse
`className`, change Default's utility classes or replace functional IDs and accessible labels.
Vendor calendar classes remain the integration hooks for react-datepicker's generated parts and
selected cells. Contract tests render the owning components, check fill markers against their
base background classes and match the production selectors;
a selector audit rejects application IDs, accessible-copy selectors and Tailwind class coupling.
The perimeter contrast checks include nested, translucent and tinted hosts and independently
positioned gradient stops in every palette, while focus and text-on-fill retain their own checks.

### Palettes

A palette is a pair of blocks in `palettes.css`: `html[data-palette="x"]:not(.dark)` and
`html[data-palette="x"].dark`. Keep the `:not(.dark)`. `html[data-palette]` alone outranks
`.dark`, so an unscoped light block leaks into dark mode for any token the dark block does not
repeat.

A palette may re-tint the neutrals (page, card, inset, float, rails, text greys, hairlines,
control borders) and replace the action family (fill, label, text, tint, border, focus ring). It
must not touch status tones, danger, chart series or speaker colours, which carry meaning and
look the same in every palette. Its page must therefore stay light enough for the shared
`--danger-text` to clear 4.5:1: Classic keeps its Windows grey (`#d4d0c8`) for the rails and uses
`#ece9d8` for the page.

`check-contrast.mjs` discovers palettes in the file and audits both blocks against the full app
pairing list.

A dark-mode fill has to clear 3:1 against the card and still carry its label at 4.5:1. Classic and
Marigold manage that by inverting the dark fill to a light colour with a dark `--action-on`.
**Always label an action fill with `text-action-on` or `text-action-on-muted`**, never with white
or another text colour; `actionFillUsage.test.ts` checks this.

## Colour

### Action, the brand

| Token | Light | Dark | Purpose |
| --- | --- | --- | --- |
| `--action` | orange-700 `#c2410c` | orange-700 `#c2410c` | Primary fills |
| `--action-hover` | orange-800 `#9a3412` | orange-800 `#9a3412` | |
| `--action-active` | orange-900 `#7c2d12` | orange-900 `#7c2d12` | |
| `--action-on` | `#ffffff` | `#ffffff` | Label on an action fill |
| `--action-on-muted` | orange-100 `#ffedd5` | orange-100 `#ffedd5` | Secondary text on an action fill |
| `--action-text` | orange-700 `#c2410c` | orange-400 `#fb923c` | Links, accents, active text |
| `--action-text-hover` | orange-800 `#9a3412` | orange-300 `#fdba74` | |
| `--action-tint` | orange-100 `#ffedd5` | orange-500 at 18% | Selected or active row |
| `--action-tint-hover` | orange-200 `#fed7aa` | orange-500 at 26% | |
| `--action-tint-fg` | orange-800 `#9a3412` | orange-200 `#fed7aa` | Text on the tint |
| `--action-border` | orange-300 `#fdba74` | orange-400 at 35% | Tint outlines |
| `--focus-ring` | orange-600 `#ea580c` | orange-400 `#fb923c` | Focus outline only |

**The fill is orange-700.** White on orange-600 is 3.56:1, below the 4.5:1 required of all text,
button labels included.

**Use `--action` for something filled and `--action-text` for something written.** They coincide
in light mode. In dark mode orange-700 carries a white label at 5.18:1 but reads at only 3.49:1 as
text on the page, so `--action-text` lifts to orange-400.

`--focus-ring` may stay lighter because it is never text: it answers to the 3:1 non-text
threshold.

### Danger

Shaped like the action family. The fill is red-600 in both themes (a white label at 4.83:1); only
the text form changes.

| Token | Light | Dark |
| --- | --- | --- |
| `--danger` | red-600 `#dc2626` | red-600 `#dc2626` |
| `--danger-hover` | red-700 `#b91c1c` | red-700 `#b91c1c` |
| `--danger-active` | red-800 `#991b1b` | red-800 `#991b1b` |
| `--danger-on` | `#ffffff` | `#ffffff` |
| `--danger-text` | red-700 `#b91c1c` | red-400 `#f87171` |
| `--danger-text-hover` | red-800 `#991b1b` | red-300 `#fca5a5` |

### Contrast tokens

Use these instead of raw Tailwind greys for body-adjacent text and borders.

| Token | Light | Dark |
| --- | --- | --- |
| `--foreground` | `#171717` | `#ededed` |
| `--contrast-muted` | `#374151` | `#e5e7eb` |
| `--contrast-helper` | `#4b5563` | `#d1d5db` |
| `--contrast-icon-muted` | `#52525b` | `#a1a1aa` |
| `--contrast-border` | `#cbd5e1` | `#4b5563` |
| `--contrast-border-strong` | `#94a3b8` | `#6b7280` |

### Surfaces

| Token | Light | Dark |
| --- | --- | --- |
| `--surface-page` | `#f8fafc` | `#161616` |
| `--surface-card` | `#ffffff` | `#202020` |
| `--surface-card-border` | `rgba(203, 213, 225, 0.58)` | `rgba(75, 85, 99, 0.38)` |
| `--surface-divider` | `rgba(203, 213, 225, 0.42)` | `rgba(75, 85, 99, 0.25)` |
| `--surface-card-shadow` | `0 1px 2px 0 rgb(15 23 42 / 0.04)` | `0 0 #0000` |
| `--surface-inset` | `rgba(241, 245, 249, 0.75)` | `rgba(255, 255, 255, 0.03)` |
| `--surface-float` | `#ffffff` | `#2a2a2a` |
| `--surface-float-border` | `rgba(203, 213, 225, 0.9)` | `rgba(148, 163, 184, 0.22)` |

The hairlines sit close to the 1.15:1 house floor in both themes on purpose; in light mode the
shadow, not the border, lifts a card. Against the dark card `--action` clears the 3:1 a resting
fill owes by only 3.15:1, so the dark page, card and float move together: lightening the card
alone fails the audit.

**A shadow token is never `none`**, in any theme or palette. Tailwind writes `shadow-card` and
`ring-*` into one `box-shadow` list, and `none` inside a list makes the whole declaration
invalid, so an element with both would draw no ring. Write "no shadow" as `0 0 #0000`, which
composes and draws nothing; `shadowTokens.test.ts` fails on a `none`.

### Controls

| Token | Light | Dark |
| --- | --- | --- |
| `--control-bg` | `--surface-card` | `--surface-card` |
| `--control-border` | `#7d8b9e` | `#7a8290` |
| `--control-placeholder` | `#6b7280` | `#9ca3af` |
| `--control-disabled-bg` | `#f1f5f9` | `rgba(255, 255, 255, 0.04)` |
| `--control-disabled-border` | `#cbd5e1` | `#3f4653` |
| `--control-disabled-fg` | `#64748b` | `#8b93a1` |

`--control-border` owes 3:1 because a control's boundary is what identifies it. Dividers and card
edges are decoration and stay hairlines, so keep `--control-border` and `--contrast-border`
separate.

**A control's fill must be `--control-bg`, never `--surface-inset`.** The inset is translucent,
and Chrome paints a `<select>`'s option popup from its computed background colour, so a
translucent fill gives a near-white popup over a dark page. `color-scheme` cannot fix this,
because an explicit background overrides it. `Select` and the settings control classes already
use `--control-bg`.

### Rails

Navigation chrome has its own surface: a warm cream in light, and a charcoal one step above the
page in dark.

| Token | Light | Dark |
| --- | --- | --- |
| `--rail-bg` | `#f7f2e9` | `#242424` |
| `--rail-border` | `#e2d9c8` | `rgba(255, 255, 255, 0.12)` |
| `--rail-fg` | `#1f2937` | `#e5e7eb` |
| `--rail-fg-muted` | `#57534e` | `#a1a1aa` |
| `--rail-item-hover` | `#efe7d8` | `#2e2e2e` |
| `--rail-item-active` | `--action-tint` | `--action-tint` |
| `--rail-item-active-fg` | `--action-tint-fg` | `--action-tint-fg` |

An item that has to stand out, such as **Update to X** while the server is behind, takes `tone` on
`NavItem`: the `info` or `warning` status fill and text, with an outline in the tone's `-fg`, since
its `-border` disappears against a light rail. Hover thickens the outline. The icon and the words
carry the meaning, never the tone alone.

### Status

Five tones, `neutral`, `info`, `success`, `warning` and `danger`, each with `-bg`, `-fg` and
`-border` tokens. `StatusBadge` maps recording states onto them: queued, processing and note
generation are `info`, told apart by a spinner and a label; uploading and paused are `warning`;
processed is `success`; error is `danger`; recorded and cancelled are `neutral`.

Light uses a tint with dark text, and dark a translucent fill with light text. The label and
outline carry the tone, so the fill is not measured (a 50-level tint on a white card is about
1.05:1). The dark fills only read correctly on an opaque surface: `NotificationToast` paints
`--surface-float` first and lays the tone's `-bg` over it.

### Chart and speaker colours

`--chart-1` to `--chart-8`, `--chart-other` and `--chart-grid` have separate values per theme.
The seventeen `--speaker-*` tokens, one per speaker palette key, are the same in both themes.
[DEVELOPMENT.md](DEVELOPMENT.md#charts) has the rules for using them.

### Overlay and stacking

| Token | Light | Dark |
| --- | --- | --- |
| `--scrim` | `rgba(15, 23, 42, 0.55)` | `rgba(0, 0, 0, 0.66)` |
| `--float-shadow` | moderate, slate-tinted | moderate, black |
| `--tooltip-bg` / `--tooltip-fg` | `#1f2937` / `#f9fafb` | `#e5e7eb` / `#111827` |

Tooltips invert against the theme, so a tooltip never looks like part of a white card.

Anything that overlays other content takes its z-index from a token, through a primitive or as
`z-[var(--z-modal)]`, never as a bare number:

| Token | Value | For |
| --- | --- | --- |
| `--z-sticky` | 30 | sticky chrome |
| `--z-dropdown` | 40 | dropdowns, menus, tooltips |
| `--z-modal` | 50 | dialogs |
| `--z-toast` | 52 | toasts: over a dialog, under a menu someone has opened |
| `--z-popover` | 55 | a context menu or popover that can open from inside a dialog |
| `--z-tour` | 10001 | the guided tour, above driver.js's own overlay at 10000 |

The tour sits above dialogs, so it never shares the page with one (#1162). `TourGuide` holds a tour
back while a modal dialog is open and ends a tour when a dialog opens during it. It finds a dialog by
the `aria-modal` that Headless UI gives every `Modal`.

Toasts rest at the bottom right, across the bottom on a phone. A bar docked at the foot of the
screen, such as the recordings list's batch bar, takes its ref from `useToastClearance`
(`lib/toastClearance.ts`), and `NotificationToast` raises its stack above any such bar it would
otherwise cover.

## Layout and density

Spacing, radii, widths and control heights are tokens. `ViewportDensityProvider` sets `data-ui-density` on `<html>`, and blocks in `tokens.css`
re-declare the layout tokens for each level, so no component needs to know the density.
`resolveDensity()` in `lib/viewportDensity.ts` makes the decision and the pre-paint script mirrors
it: the user's explicit choice, or under **Automatic (by window size)**, Compact for a window at
least 1024px wide and no larger than 1920 × 1080, and Comfortable otherwise.

A hard-coded padding or radius opts a component out of density. Use or extend the tokens. The
radius tokens are also utilities: `rounded-surface`, `rounded-surface-subtle` and
`rounded-surface-panel`.

| Token group | Members |
| --- | --- |
| Root sizing | `--app-root-font-size` |
| Workspace | `--workspace-gap`, `--workspace-padding-x`, `--workspace-padding-x-md`, `--workspace-padding-y`, `--workspace-padding-y-md` |
| Workspace width | `--workspace-max-width-dense`, `--workspace-max-width`, `--workspace-max-width-wide`, `--workspace-max-width-feature` |
| Surfaces | `--surface-radius`, `--surface-radius-subtle`, `--surface-radius-panel`, `--surface-padding`, `--surface-padding-lg` |
| Controls | `--control-height-lg` |
| Line height | `--leading-relaxed-step` (Dense only) |

`useViewportDensity().isCompact` is true for compact and dense alike, so layout code that narrows
a rail for compact narrows it for dense too.

### Dense

Dense is opt-in only: Automatic never chooses it. Its block starts from compact's values and
tightens them, split by input. Keep that split when tuning it.

- **Everywhere:** spacing that is never a touch target (workspace gaps and padding, card padding,
  surface radii), wider workspace caps to offset the smaller root size, and
  `--leading-relaxed-step`, which Tailwind's `leading-relaxed` reads (1.625 by default, 1.45 in
  Dense).
- **`@media (pointer: fine)` only:** the 14px root font size that every rem padding and height
  hangs off, and `--control-height-lg` (2.5rem). On a coarse pointer Dense keeps compact's 15px
  root and 3.25rem controls, so it never makes a touch target smaller than Compact does.

### Corner radii

Every radius is a multiple of `--radius-scale`: 1 by default, 0.5 under
`html[data-corners="subtle"]` and 0 under `html[data-corners="square"]`. `globals.css`
re-declares Tailwind's `rounded` and `rounded-xs` through `rounded-4xl` at their stock sizes times
the scale, so `rounded-lg` is still 8px by default and follows the Corner style setting.

- **Text-bearing pills** (a tag, a status badge, a count) use `rounded-pill`, backed by
  `--pill-radius`. A pill is half its height, not a length, so it cannot be scaled; Subtle sets
  `--pill-radius` to 0.375rem and Square to 0.
- **`rounded-full` is for true circles** (avatars, dots, round icon buttons, spinners), which
  stay circles in every corner style.
- **An arbitrary radius goes through the scale**, as in `rounded-[calc(5px*var(--radius-scale))]`.
  A bare `rounded-[5px]` ignores the setting.

`radiusUsage.test.ts` fails on `rounded-full` with horizontal padding in one class string, and on
an arbitrary radius without the scale.

Third-party corners follow the scale too: the typography plugin's `<pre>` and `<kbd>` (in
`globals.css`) and every fixed radius in react-datepicker's stylesheet (`datepicker-radius.css`,
checked against the library by `datepickerRadius.test.ts`).

**Deliberate exceptions.** These stay round under Subtle and Square, because their shape is what
they are:

- circles: avatars, colour and status dots, round icon buttons (the chat button, calendar month
  arrows), spinners, the selected day in the task deadline calendar, react-datepicker's clear
  button;
- the `Switch` track and thumb;
- progress and level bars (uploads, document parsing, model downloads, the capture level meters);
- scrollbar thumbs.

### Width is a property of the surface, not of the app

There is no single content width. Each surface declares its cap through a `workspace-shell-*`
class on `Workspace` or, as the people page does, by reading the token directly.

| Token | Comfortable | Compact | Dense | Used by |
| --- | --- | --- | --- | --- |
| `--workspace-max-width-dense` | 120rem | 112rem | 128rem | dashboard, people, live capture |
| `--workspace-max-width-wide` | 80rem | 74rem | 84rem | tasks |
| `--workspace-max-width` | 72rem | 68rem | 76rem | the `Workspace` default |
| `--workspace-max-width-feature` | 64rem | 60rem | 68rem | the recordings landing panel |

A wide surface spends extra width on **more columns, not wider ones**. No text column grows past a
comfortable reading measure.

### The column model

The dashboard and the live capture view lay modules out in columns. The dashboard uses three
breakpoints, chosen so a column is never narrower than about 340px:

| Workspace width | Columns | Split |
| --- | --- | --- |
| below 54rem | 1 | |
| 54rem to 74rem | 2 | 1.1 / 1 |
| 74rem and above | 3 | 1.25 / 1 / 0.85 |

Its columns group by subject. The calendar takes the widest first column, with the month grid
and the agenda under it. The task list has the second to itself. Capture takes the narrowest
third, with what it produced under it: Meet Now, anything processing, then Recent Meetings.

The rules:

- **Query the workspace, not the viewport.** The nav rail is resizable and collapsible, so the
  viewport does not tell the grid how wide it is. Do not "simplify" these container queries back
  to `lg`/`xl`/`2xl`.
- **A panel that subdivides queries itself.** Any `grid-cols` inside a panel that can land in a
  column belongs behind a container query on that panel. Settings does this throughout:
  `SettingsCard` and `SettingsBlock` are containers, `SettingsRow` switches layout on its own
  width, and every grid under `components/settings/` queries its block or card. The meeting
  view's Analytics tab queries its own scroll region, because it sits in a resizable panel
  between two collapsible rails.
- **Never mix a `px` arbitrary breakpoint with the rem-based scale.** Tailwind cannot order
  `1600px` against `80rem`, so the rule it emits later can win at every width. Keep every
  breakpoint in one unit.
- **Columns are `items-stretch`**, so they end level. A module that would overflow takes
  `flex-1 min-h-0 overflow-auto` and scrolls inside itself instead of pushing the grid taller.
- **Every column has exactly one module that absorbs the leftover height.** The others keep their
  natural height: Meet Now and the month grid stay the size they need, while the agenda, the
  task list and Recent Meetings take what is left.
- **Do not cap the fill.** A `max-height` on the grid leaves it shorter than its own content once
  a column is long, and one on a module makes that column's cards end above the others. If a tall
  display ever makes an empty module look odd, cap that module.
- **The grid takes the height the window has left**, through `grow` the whole way down from the
  workspace. A percentage height computes to zero in this chain. Use `grow` and not `flex-1`, so a
  column taller than the window pushes past instead of being squeezed.
- **A column that nothing fills does not exist.** The third column appears only when Recent
  Meetings or a processing card has something to show; otherwise capture folds back into the
  second column.
- **Modules are direct children of the grid.** Column wrappers take `display: contents` at one
  column, so every module joins one flex column and `order-*` can sequence them freely. The phone
  order is action first: Meet Now, anything processing, the agenda, tasks, Recent Meetings, and
  the month grid last. The desktop order inside a column is set separately, with a
  container-query `order` override.

**The live capture view** has a toolbar across the top (recording state, meeting name, waveform,
controls, document upload) and, from 54rem, two columns. The first holds the transcript, replaced
by a progress card once recording stops, with notes and documents under it. The second, slightly
wider, holds Meeting Edge guidance, which absorbs height and scrolls inside its cell. In the first
column the transcript absorbs while recording and the notes editor afterwards.

This view hands down a definite height instead of a floor: `Workspace` gets `h-full` (the
dashboard has `min-h-full`), with `min-h-0` down the chain and `grid-template-rows: minmax(0, 1fr)`
on the grid. Without all three the tallest column sizes the row and no panel can scroll. **A
child of an absorbing module takes the height its card was given**: from 54rem the transcript
window is `min-h-0` and the card clips what it cannot hold. Its 14rem floor applies only in the
stacked layout below 54rem, where the page scrolls.

**Tables in narrow containers** use `.analytics-table` or `.settings-table` from `globals.css`.
Below 34rem of container width the header row goes and each row becomes a list labelled from its
cells' `data-label` attributes, with one DOM at every width. A cell without a `data-label`, such
as the row's actions, spans the row.

### Collapsible surfaces

Both rails and both meeting side panels collapse, and each collapse state persists in the
navigation store (`navigation-storage`). The collapse control sits in the surface's own header, a
slim strip carries the re-open control, nothing auto-collapses, and mobile keeps its own layouts
(drawer, full-width list, tabs). The meeting view's Speakers and Chat panels collapse
independently: collapsing one gives the other the full column height, and collapsing both
reduces the right column to an icon strip. The recordings rail collapses to the nav rail's strip
width so the two align.

### Surface nesting

The flat canon's two-level rule, as a fix pattern. A nested surface steps down:

| Depth | Wrong | Right |
| --- | --- | --- |
| Outer | `bg-surface-card` + border + `shadow-card` | unchanged |
| Second | `bg-surface-card` + border + `shadow-card` | `bg-surface-inset`, no border, no shadow |
| Third | `bg-surface-card` + border + `shadow-card` | no surface at all: spacing and a divider |

A surface is a region of the page with a solid card fill and a hairline border. A button, pill,
input or calendar cell that uses the card fill as a control background does not count as a
level.

### Modules

A dashboard module is a presentational component:

- **It does not render its own empty state.** The parent omits it when there is nothing to show.
- **There is a floor.** The calendar, the agenda, Meet Now and the task list always render, so
  the dashboard is never blank.
- **Data comes from the parent.** Where two modules are two views of one subsystem, the parent
  calls the hook once and passes the result to both, so the request is not made twice.

## Primitives

Shared components in [frontend/src/components/ui/](../frontend/src/components/ui/) consume tokens
only. Build a surface from these before reaching for raw elements.

| Primitive | Use for |
| --- | --- |
| `Button` | Any labelled action. `variant`: primary, secondary, ghost, danger. `size`: sm, md, lg. `loading` swaps the leading icon for a spinner, keeping the label so the control does not resize, and ignores clicks, a submit button's included. The button stays enabled and marked `aria-disabled`, even when `disabled` is also set, because Chrome moves focus from a disabled button to the page body. |
| `IconButton` | An action with no label. `aria-label` is required, as the control's only name. The smallest size draws a 16px glyph in a 40px box, so the target stays reachable. `loading` works as on `Button`. |
| `touchTarget.ts` | Gives a control at `sm` the full 44 × 44px target on a touch screen: `TOUCH_TARGET_SQUARE` for an `IconButton`, `TOUCH_TARGET_HEIGHT` for a `Button`. The sizes are px, so the smaller root of compact and dense cannot shrink them. |
| `Card` | The resting surface. `interactive` turns on the tint-and-border hover. |
| `Badge`, `StatusBadge` | Pills. `StatusBadge` maps a `RecordingStatus` to a tone, a glyph and a label. |
| `Input`, `Select` | Form fields, both built on the shared `fieldChrome` helper. `Select` is a native select, for the platform picker on a phone; it relies on `color-scheme` (see [Themes](#themes)). |
| `Modal` | Every dialog. Wraps the Headless UI dialog for the focus trap, scroll lock, Escape handling and portal, and adds the plain scrim, the float surface and shadow, `--z-modal`, and a height cap so a tall modal keeps its actions on screen on a phone. Headless UI puts focus back on the element that opened the dialog; an action that removes that element sets `returnFocus` first, and focus goes there once the dialog has gone. A dialog whose form sits below a long run of links passes `skipLink`: the first Tab stop, before the title and the close control, hidden until it has focus, which moves focus to the element it names (**Skip to contact details** in **Person Details**). |
| `Switch`, `ModernDatePicker`, `MultiSelect` | Widgets on the same tokens. |
| `Tooltip`, `InfoTip` | Short text on hover or keyboard focus, in the inverted `--tooltip-*` colours. `InfoTip` is a small "i" `IconButton` with the touch target, for explaining the control beside it: a press pins the text, so it opens on a phone too. Escape closes either without closing the dialog it sits in, and a press outside lets a pinned one go. The bubble stays in the page while hidden and is positioned with `useAnchoredPanel`, so a field can name its `id` in `aria-describedby` and a dialog does not clip it. |
| `useAnchoredPanel` | Positions a dropdown or popover against its trigger with `position: fixed`, flipping above when there is more room and clamping to the viewport, so a panel opened inside a modal is not clipped. |
| `FitText` | A single line that must fit its container, such as the meeting title. Steps the font down from a designed size to a readability floor, then wraps to two clamped lines. |

### Native bases and style hooks

`nativeBases.tsx` supplies `ButtonBase`, `InputBase`, `SelectBase` and `TextareaBase` for controls
that already have their own token-backed recipes. The styled primitives use these same hosts.
The bases forward native props and refs verbatim, add no wrappers, and do not merge classes,
invent ids or supply a button type. An omitted type keeps the browser's submit behaviour.
Keep the existing styled primitives for new standard controls; use a base where an existing
recipe or layout needs its native element unchanged.

`SurfaceBase` preserves the original semantic tag through `as` and distinguishes `card`,
`inset`, `float` and `pane` surfaces through `kind`. It adds no padding, border or shadow.
`Card` and settings surfaces retain their existing token-backed recipes on this shared seam.
A control, divider, avatar or placeholder using a card background is not itself a card.
Linked recording cards put the same surface markers directly on Next's `Link`, retaining
its navigation, prefetching and anchor behaviour.

The `data-ui` markers are inert under Default. Buttons distinguish `data-ui-chrome="action"`
from `plain` rows, tabs and text controls. Text and date/time inputs use `data-ui-input="field"`;
checkbox, radio, range, file, color, hidden and button-like inputs use `data-ui-input="native"`.
Surfaces expose `data-ui-surface`; Modal and custom widgets mark their existing host nodes
without replacing Headless UI or vendor DOM. Style CSS targets these markers under
an explicit `html[data-style="…"]` selector while continuing to consume palette, radius,
density and shadow tokens. Do not style all buttons indiscriminately, change native controls
into text fields, or use a shadow declaration that erases selection rings. Default must remain
pixel-identical to an unset style attribute.

**A raw button busy with its own request behaves as a loading `Button` does.** Where a control
cannot be a `Button`, such as a settings button drawn from `settingsControls.ts`, spread
`loadingButtonProps` from `ui/loadingButton.ts` rather than setting `disabled` for the wait, and
pair its `disabled:` classes with `aria-disabled:` ones (the settings classes already do). It then
keeps keyboard focus and ignores clicks until the request ends.

### Settings pages

Settings has its own primitives in
[frontend/src/components/settings/](../frontend/src/components/settings/), and a settings page is
built from them alone.

- **`SettingsCard`** is the only container: a title with optional description, status badge and
  header control, then rows and blocks separated by hairlines. No card nests inside another.
- **`SettingsRow`** puts a label and description on the left and one control on the right, and
  stacks them below 26rem of its own width. Side by side, the control column never takes the
  label's last 10.5rem: a column a row widens, such as `SETTINGS_CONTROL_COLUMN_WIDE`, narrows
  in a narrow row instead, so never pass a `max-w` class to it. Pass `controlId` for a single control: the label
  becomes a real `<label>` for it, and the description takes the id `${controlId}-help` for the
  control's `aria-describedby`. A group of controls takes `labelId` and `aria-labelledby`
  instead. Rows carry no leading icon; category icons stay in the navigation.
- **`SettingsBlock`** holds what is not a label and a control: tables, meters, consoles, editors.
  With no label, description, aside or inset it renders its children straight into its padded
  cell, so a layout class passed to it, such as `space-y-4` or `flex`, reaches them. With a
  header, the content sits in its own wrapper under it.
- **Controls** take their classes from `settingsControls.ts` or the `ui/` primitives:
  `SETTINGS_INPUT_CLASS`, `SETTINGS_SELECT_CLASS` and `SETTINGS_TEXTAREA_CLASS` for fields, the
  three `SETTINGS_BUTTON_*` classes, `SETTINGS_VALUE_CLASS` for a read-only value, and
  `SETTINGS_CONTROL_END` for a switch or lone button held at the card's right edge.
  `settingsControls.test.ts` fails on a hand-written focus ring, a translucent fill on a field, and
  a `divide-y` with no colour token.

**Scope badges.** A setting belongs to the signed-in person unless marked **Everyone** (one value
for the whole installation) or **This browser** (kept in local storage). Declare scope once, as
`scope` on the setting's entry in `settingsRegistry.ts`; the card, row or labelled block that
renders the entry's id shows the badge, and so do search results. When every setting in a card
shares a scope, the card's own entry declares it and the badge goes on the title, and rows of the
same scope leave it to the card. A card that renders part of an entry under another id names the
entry with `scopeId`. Administrator-only pages carry no badges, since everything on them applies
to the whole installation. `settingsScope.test.tsx` keeps those pages unmarked, keeps browser
settings off the `Settings` object, and checks that every scoped entry is rendered.

## Typography

Geist and Geist Mono are served from files in the repository, so a build downloads nothing.
[frontend/src/app/fonts/geist.ts](../frontend/src/app/fonts/geist.ts) declares them with
`next/font/local`, and [geist.css](../frontend/src/app/fonts/geist.css) beside it sets
`--font-geist-sans` and `--font-geist-mono` on `body`, which `@theme inline` maps to Tailwind's
`--font-sans` and `--font-mono`. Geist Sans is set once on `body` in `globals.css`, so an element
needs `font-sans` only to override something back to the default. Apply Geist Mono with
`font-mono`.

Lucide is the only icon set.

### Font files

The files in `frontend/src/app/fonts/` are Google Fonts' build of Geist 1.800 and Geist Mono
1.701: the variable font (`wght` 100 to 900), split into Google's subsets. Both families have
latin, latin-ext, cyrillic, cyrillic-ext and vietnamese, and Geist Mono adds symbols2 for box
drawing. They are byte for byte the files `next/font/google` downloaded into the frontend image
before the app served its own, so the app renders as it did.

- **One `@font-face` per subset**, carrying Google's `unicode-range`, so a browser fetches a
  subset only when the page uses a character from it. Keep Google's order: where two ranges
  overlap, the face declared last wins, and that is latin.
- **Only latin is preloaded.**
- **The fallbacks are fixed values.** `geist.css` declares Arial with the metric overrides
  `next/font/google` generated for these families. `next/font/local` would measure the files
  instead and arrive at slightly different figures.
- **To update them**, request `https://fonts.googleapis.com/css2?family=Geist:wght@100..900`
  (and `Geist+Mono`) with a browser's user agent, so the response lists woff2 files, then replace
  one file per subset and copy each `unicode-range` into its call. `selfHostedFonts.test.ts` fails
  on a file that is not declared, a subset out of order and any import of `next/font/google`.

Geist is under the SIL Open Font License 1.1, in `OFL.txt` beside the files. The marketing site
serves copies of the two latin files and the licence from `site/public/fonts/`, so an update here
is copied there too ([SITE.md](SITE.md#fonts)).

### The heading scale

`density-heading-page` and `density-heading-section` carry the fluid heading sizes: one clamp
below the desktop breakpoint and another under compact or dense density. **Keep their font-size
rules outside the cascade layers.** Inside `@layer components` they lose to the `text-*`
utilities on the same element, because layer order beats selector specificity. Keep each clamp's
upper bound at the largest `text-*` size the class is paired with, so a clamp only ever steps a
heading down.

A heading that must fit its own content, such as the meeting title, uses `FitText`.

## Accessibility

The contrast target is WCAG 2.2 AA, enforced by
[frontend/scripts/check-contrast.mjs](../frontend/scripts/check-contrast.mjs). It parses the token
blocks in `tokens.css`, `palettes.css`, `styles.css`, `depth-dark.css`, `depth-gradient.css` and the
marketing site's `site-tokens.css`. It resolves `var()`, Classic's nested sRGB colour mixes
and Depth's effective dark Oklab role mixes, composites translucent values over their backdrop
stack, and measures a declared list of
pairings across 32 themes: five palettes × two modes × three styles in the app, and the
site's unchanged light and dark. It runs as `npm run check:contrast` in the `Frontend lint` CI job and as
`node frontend/scripts/check-contrast.mjs` in the `Site build` job.

**A new token used as a foreground or background needs its pairings added to the script.** A
pairing that cannot be expressed in tokens means a token is missing; fix the tokens instead of
adding literals to the list.

The thresholds:

- **4.5:1** for text, including button labels and placeholder text.
- **3:1** for large text and for what identifies a component or its state: a control's boundary,
  a resting action or danger fill, a focus ring. Disabled control text is also held to 3:1. Card
  edges, dividers and the outline of a pill whose fill and label already carry the meaning are
  not held to 3:1.
- **1.15:1**, a house floor rather than a WCAG requirement, for decorative separators, chart and
  speaker colours (every series is directly labelled), and a float against the scrimmed content
  behind it. It stops a hairline drifting to invisible.

Depth's decorative borders on gradient-painted surfaces are exempt from the house floor:
their existing palette values remain unchanged. Flat rail separators, chart series and
speaker colours retain their existing checks; identifying grips, controls and focus indicators
still require 3:1.

Beyond contrast, conformance is checked by hand. There is no `axe` or Playwright check, and the
few `jsx-a11y` rules in Next's ESLint config only warn, so verify keyboard reachability and
screen-reader behaviour when changing the interface. The primitives carry what they can:
a required label on `IconButton`, `aria-invalid` and `aria-describedby` on `Input` and `Select`,
`aria-busy` and `aria-disabled` on a loading `Button`, and the focus trap in `Modal`.

## The marketing site

The site in `site/` imports `frontend/src/app/tokens.css` from `Base.astro`, so it cannot disagree
with the app about what a token means. [SITE.md](SITE.md) owns the site's composition, voice,
claims and preview runbook; this section covers its tokens.

**Every site token family must answer to both theme inputs**: the OS `prefers-color-scheme` and
the explicit choice the header toggle stores and `Base.astro` stamps as `data-theme` before first
paint. `site/plugins/tokens-theme.mjs` generates both dark rules from one set of declarations:
`:root:not([data-theme="light"])` inside the media query and `:root[data-theme="dark"]` outside
it. Test the two combinations where the inputs disagree.

`site/src/styles/site-tokens.css` holds the families the app has no equivalent of: syntax
highlighting, the screenshot frame's chrome, the closer band's inverse and ghost buttons, the
marketing type scale, and the effects below. They are tokens so the contrast audit can measure
them. `Base.astro` must import the file as a module; the plugin fails the build if `site.css`
`@import`s it, since an inlined import never reaches the plugin.

**The quick-start code block is dark in both themes**, on its own `--code-bg` (`#111827`), with
one syntax palette. It is the one site surface that ignores the theme. It reaches 16.96:1 against
the light page and keeps the worst syntax pairing at 6.92:1.

The site departs from the flat canon in four site-only ways, all decoration over fills the gate
already checks:

- a halo and a 1px inset white top edge on the primary button (`--glow-action`, `--glow-inset`);
- a soft radial wash (`--hero-wash`) behind the hero and the agent band;
- a faint vertical gradient (`--band-wash`) on each `.band` section;
- an orange edge on every screenshot frame (`--frame-accent`), and a softer, wider lift on
  floating cards (`--lift`, `--lift-strong`) than the app's resting shadow.

The audit covers the site as two extra themes, `site-light` and `site-dark`, through
`SITE_PAIRINGS` in `check-contrast.mjs`. It has two blind spots:

- **It checks only the pairings it has been given.** New site furniture needs its pairing.
- **It measures values, never whether the rule holding them applies.** A dark block no visitor
  can reach still passes. Reachability is checked by the build (`tokens-theme.mjs` throws on a
  file it cannot parse) and in a browser across the four-way theme matrix in [SITE.md](SITE.md).

## Exported documents

PDF and Word exports are printed pages, so they take the light theme's values whatever theme the
reader uses in the app: `--foreground` for text, `--action` orange for the letterhead rule,
section underlines, table header rules and links, and the `--speaker-*` and `--chart-*` values for
series, keyed exactly as the Analytics tab keys them. The values are copied into
`backend/services/exports/theme.py`, because the backend cannot read `tokens.css`; change both
together.

The flat canon holds on the page. Type is Geist, SemiBold for headings, with Geist Mono for
transcript timestamps in the PDF.

Two rules are specific to print. A speaker's colour is used as is for a dot, a bar or a row
marker, but a speaker name set in that colour is darkened until it reaches 4.5:1 on white, so
yellow or lime still reads as the same person. With **Nojoin branding** turned off
under **Settings > Appearance > Exported files**, the orange becomes slate (`#334155`) and the logo and footer line
go, so a plain export carries no Nojoin colour.

## Related documentation

- [ARCHITECTURE.md](ARCHITECTURE.md): where the web client sits in the system.
- [DEVELOPMENT.md](DEVELOPMENT.md): running and building the frontend, and the chart colour rules.
- [USAGE.md](USAGE.md): the interface as a user encounters it.

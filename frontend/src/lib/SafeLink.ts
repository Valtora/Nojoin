import { Link, type LinkOptions } from '@tiptap/extension-link';
import { Plugin, PluginKey } from '@tiptap/pm/state';

/**
 * The link mark for meeting notes and chat answers.
 *
 * Their text comes from editors of a shared meeting and from AI output that
 * can repeat a transcript or a document, and tiptap-markdown parses the raw
 * HTML in it. Tiptap's own link mark keeps the `rel`, `target` and `class` an
 * `<a>` arrives with, so a parsed link could replace `noopener`, or take a
 * class that lays it over the page. This mark stores only `href` and `title`,
 * and always renders its own `target`, `rel` and class. Links that are not
 * http, https or mailto are not parsed as links at all, and a click in an
 * editable editor opens the link without access to this page.
 */

const SAFE_PROTOCOLS = new Set(['http:', 'https:', 'mailto:']);

export const SAFE_LINK_TARGET = '_blank';
export const SAFE_LINK_REL = 'noopener noreferrer';
export const SAFE_LINK_WINDOW_FEATURES = 'noopener,noreferrer';

/** The URL as the browser reads it, or null for one without a scheme. */
function absoluteUrl(href: string): URL | null {
  try {
    return new URL(href);
  } catch {
    return null;
  }
}

/** An absolute http, https or mailto URL. */
export function isSafeLinkHref(href: unknown): href is string {
  if (typeof href !== 'string' || !href) {
    return false;
  }
  const url = absoluteUrl(href);
  return url !== null && SAFE_PROTOCOLS.has(url.protocol);
}

// Autolink and paste check the text as typed, such as `example.com`, before
// linkify gives it a scheme, so text without a scheme keeps Tiptap's check.
const isAllowedUri: LinkOptions['isAllowedUri'] = (url, { defaultValidate }) =>
  absoluteUrl(url) ? isSafeLinkHref(url) : defaultValidate(url);

/** Opens a link clicked in an editable editor in a new tab with no opener. */
function openLinkOnClick(): Plugin {
  return new Plugin({
    key: new PluginKey('safeLinkClick'),
    props: {
      handleClick: (view, _pos, event) => {
        // A read-only editor leaves the click to the browser, which follows
        // the anchor with the target and rel rendered below.
        if (event.button !== 0 || !view.editable) {
          return false;
        }
        const link = event.target instanceof Element ? event.target.closest('a') : null;
        const href = link && view.dom.contains(link) ? link.getAttribute('href') : null;
        if (!isSafeLinkHref(href)) {
          return false;
        }
        window.open(href, SAFE_LINK_TARGET, SAFE_LINK_WINDOW_FEATURES);
        return true;
      },
    },
  });
}

export const SafeLink = Link.extend({
  addOptions() {
    return {
      ...(this.parent?.() as LinkOptions),
      // Tiptap's click handler opens links with no window features, so the
      // new tab could reach this page. The plugin below opens them instead.
      openOnClick: false,
      isAllowedUri,
      // Only the class is read from here; target and rel are fixed.
      HTMLAttributes: { class: null },
    };
  },

  addAttributes() {
    return {
      href: {
        default: null,
        parseHTML: (element) => element.getAttribute('href'),
      },
      title: {
        default: null,
      },
    };
  },

  parseHTML() {
    return [
      {
        tag: 'a[href]',
        getAttrs: (dom) => (isSafeLinkHref((dom as HTMLElement).getAttribute('href')) ? null : false),
      },
    ];
  },

  renderHTML({ HTMLAttributes }) {
    const attributes: Record<string, string> = {};
    if (isSafeLinkHref(HTMLAttributes.href)) {
      attributes.href = HTMLAttributes.href;
      attributes.target = SAFE_LINK_TARGET;
      attributes.rel = SAFE_LINK_REL;
    }
    if (typeof HTMLAttributes.title === 'string' && HTMLAttributes.title) {
      attributes.title = HTMLAttributes.title;
    }
    const className = this.options.HTMLAttributes.class;
    if (typeof className === 'string' && className) {
      attributes.class = className;
    }
    return ['a', attributes, 0];
  },

  addProseMirrorPlugins() {
    // First, so a link click never reaches Tiptap's handler.
    return [openLinkOnClick(), ...(this.parent?.() ?? [])];
  },
});

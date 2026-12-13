import DOMPurify from 'dompurify'
import { marked } from 'marked'

export interface OutlineEntry {
  id: string
  text: string
  depth: 2 | 3
}

function slug(text: string, used: Set<string>) {
  const base =
    text
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-|-$/g, '') || 'section'
  let id = base
  let n = 2
  while (used.has(id)) id = `${base}-${n++}`
  used.add(id)
  return id
}

/** Render a chat summary to sanitized HTML, with heading anchors and an outline. */
export function renderSummary(md: string): { html: string; outline: OutlineEntry[] } {
  const outline: OutlineEntry[] = []
  const used = new Set<string>()
  const renderer = new marked.Renderer()
  renderer.heading = ({ tokens, depth }) => {
    const text = tokens.map((t) => ('text' in t ? t.text : t.raw)).join('')
    const id = slug(text, used)
    if (depth === 2 || depth === 3) outline.push({ id, text, depth })
    const inner = marked.Parser.parseInline(tokens)
    return `<h${depth} id="${id}">${inner}</h${depth}>`
  }
  renderer.paragraph = ({ tokens }) => {
    const inner = marked.Parser.parseInline(tokens)
    const raw = tokens.map((t) => t.raw).join('')
    return /^Sources:\s/.test(raw) ? `<p class="sources">${inner}</p>` : `<p>${inner}</p>`
  }
  // Summaries use "~" to mean "about" (~40 rps ... ~2.5 s); GFM would turn a
  // pair of them into strikethrough, so print the tildes instead.
  renderer.del = ({ tokens }) => `~${marked.Parser.parseInline(tokens)}~`
  // Some summaries put the Sources line straight after a paragraph; give it a paragraph of its own.
  const source = md.replace(/([^\n])\n(Sources:\s)/g, '$1\n\n$2')
  const html = marked.parse(source, { renderer, async: false, gfm: true }) as string
  return { html: DOMPurify.sanitize(html, { ADD_ATTR: ['id'] }), outline }
}

const STOPWORDS = new Set(
  'a an and are as at be but by did do does for from had has have how i in is it my of on or so that the this to was we were what when where which who why will with you'.split(' '),
)

/** Drop markdown emphasis and code markers from a plain-text snippet. */
export function plainSnippet(text: string): string {
  return text
    .replace(/\*\*|__|`/g, '')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/^\s*[-*]\s+/gm, '')
}

/** Split text around query terms so matches can be wrapped in <mark>. Whole words that start with a term are marked, so "fail" marks "failed". */
export function highlightParts(text: string, query: string): { text: string; hit: boolean }[] {
  const terms = Array.from(
    new Set(
      query
        .toLowerCase()
        .split(/[^\p{L}\p{N}_.-]+/u)
        .filter((t) => t.length > 1 && !STOPWORDS.has(t)),
    ),
  )
  if (!terms.length) return [{ text, hit: false }]
  const escaped = terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
  const re = new RegExp(`(?<![\\p{L}\\p{N}])((?:${escaped.join('|')})[\\p{L}\\p{N}]*)`, 'giu')
  // With one capture group, split() alternates plain text (even) and matches (odd).
  return text
    .split(re)
    .map((part, i) => ({ text: part, hit: i % 2 === 1 }))
    .filter((p) => p.text)
}

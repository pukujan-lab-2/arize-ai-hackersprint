// Deterministic metro-area constellation layout for authorities that share the same court or capitol.
// A single authority stays at its exact coordinate; two or more co-located authorities fan out into
// clean concentric rings around their shared hub so every citation is visible, numbered, and clickable
// with curved citation arcs between them instead of piling into one blob.

import { locate, type Category, type Citation, type Location } from "@/lib/citations";

export type AuthorityPin = {
  /** Unique per-authority key used by DOM markers, arcs, and the Tour. */
  key: string;
  /** Logical court/place key (from `locate(c).key`) used by the Places tab and place-wide focus. */
  placeKey: string;
  /** Full readable tooltip and detail label. */
  label: string;
  /** Concise label shown under the pin dot when zoomed in. */
  shortName: string;
  /** Compact number inside the dot matching `[n]` in the memo. */
  badge: string;
  loc: Location;
  /** `[lng, lat]` for MapLibre. */
  lngLat: [number, number];
  citations: Citation[];
};

const HUB_RADIUS_DEG = 0.04;
const CAT_ORDER: Record<Category, number> = { statute: 0, county: 1, state: 2, federal: 3 };

/** Stable key identifying one authority pin across the map and the Tour. */
export function authorityPinKey(citation: Citation, index: number): string {
  return `auth:${index}:${citation.id || citation.ref || index}`;
}

function pinBadge(citation: Citation, index: number): string {
  const cleaned = String(citation.ref || "").replace(/[[\]\s]/g, "");
  return cleaned || String(index + 1);
}

function conciseName(citation: Citation): string {
  const raw = String(citation.title || citation.citation || citation.id || "Authority")
    .replace(/\s+/g, " ")
    .trim();
  if (raw.length <= 26) return raw;
  return `${raw.slice(0, 25).trimEnd()}…`;
}

type Entry = {
  citation: Citation;
  index: number;
  loc: Location;
};

/**
 * Lay out every authority on the map. Hubs within `HUB_RADIUS_DEG` (for example, Denver courts and
 * the Colorado State Capitol, or the U.S. Supreme Court and U.S. Code in D.C.) share one clean layout
 * so their rings never collide.
 */
export function spreadPins(citations: Citation[]): AuthorityPin[] {
  const hubs: { anchorLat: number; anchorLon: number; items: Entry[] }[] = [];

  for (let index = 0; index < citations.length; index += 1) {
    const citation = citations[index];
    const loc = locate(citation);
    const [lat, lon] = loc.ll;
    const hub = hubs.find((h) => Math.hypot(h.anchorLat - lat, h.anchorLon - lon) <= HUB_RADIUS_DEG);
    if (hub) hub.items.push({ citation, index, loc });
    else hubs.push({ anchorLat: lat, anchorLon: lon, items: [{ citation, index, loc }] });
  }

  const out: AuthorityPin[] = [];

  for (const hub of hubs) {
    const items = hub.items;
    if (items.length === 1) {
      const { citation, index, loc } = items[0];
      out.push({
        key: authorityPinKey(citation, index),
        placeKey: loc.key,
        label: `${citation.title || citation.id || "Authority"} — ${loc.label}`,
        shortName: conciseName(citation),
        badge: pinBadge(citation, index),
        loc,
        lngLat: [loc.ll[1], loc.ll[0]],
        citations: [citation],
      });
      continue;
    }

    const sorted = [...items].sort((a, b) => CAT_ORDER[a.loc.cat] - CAT_ORDER[b.loc.cat] || a.index - b.index);
    const avgLat = sorted.reduce((sum, e) => sum + e.loc.ll[0], 0) / sorted.length;
    const avgLon = sorted.reduce((sum, e) => sum + e.loc.ll[1], 0) / sorted.length;
    const lonScale = 1 / Math.max(0.25, Math.cos((avgLat * Math.PI) / 180));
    const n = sorted.length;

    const placed: { entry: Entry; lngLat: [number, number] }[] = [];
    if (n <= 7) {
      const r = 0.08 + 0.012 * n;
      for (let i = 0; i < n; i += 1) {
        const angle = -Math.PI / 2 + (2 * Math.PI * i) / n;
        placed.push({
          entry: sorted[i],
          lngLat: [avgLon + r * Math.cos(angle) * lonScale, avgLat + r * Math.sin(angle)],
        });
      }
    } else {
      const innerCount = 5;
      const outerCount = n - innerCount;
      const r1 = 0.09;
      const r2 = 0.18;
      for (let i = 0; i < innerCount; i += 1) {
        const angle = -Math.PI / 2 + (2 * Math.PI * i) / innerCount;
        placed.push({
          entry: sorted[i],
          lngLat: [avgLon + r1 * Math.cos(angle) * lonScale, avgLat + r1 * Math.sin(angle)],
        });
      }
      for (let j = 0; j < outerCount; j += 1) {
        const angle = -Math.PI / 2 + Math.PI / outerCount + (2 * Math.PI * j) / outerCount;
        placed.push({
          entry: sorted[innerCount + j],
          lngLat: [avgLon + r2 * Math.cos(angle) * lonScale, avgLat + r2 * Math.sin(angle)],
        });
      }
    }

    for (const { entry, lngLat } of placed) {
      const { citation, index, loc } = entry;
      out.push({
        key: authorityPinKey(citation, index),
        placeKey: loc.key,
        label: `${citation.title || citation.id || "Authority"} — ${loc.label}`,
        shortName: conciseName(citation),
        badge: pinBadge(citation, index),
        loc,
        lngLat,
        citations: [citation],
      });
    }
  }

  return out;
}

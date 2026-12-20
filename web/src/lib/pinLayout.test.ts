import { describe, expect, it } from "vitest";
import type { Citation } from "./citations";
import { authorityPinKey, spreadPins } from "./pinLayout";

function dist(a: [number, number], b: [number, number]): number {
  return Math.hypot(a[0] - b[0], a[1] - b[1]);
}

describe("spreadPins", () => {
  it("keeps a single authority at its exact coordinate", () => {
    const cites: Citation[] = [
      { id: "People v. Single", title: "People v. Single", ref: "[1]", court: "Colorado Court of Appeals" },
    ];
    const pins = spreadPins(cites);
    expect(pins).toHaveLength(1);
    expect(pins[0].lngLat).toEqual([-104.9897, 39.7393]);
    expect(pins[0].badge).toBe("1");
    expect(pins[0].key).toBe(authorityPinKey(cites[0], 0));
  });

  it("fans 12 co-located Denver and Capitol authorities into distinct non-overlapping pins", () => {
    const cites: Citation[] = [
      ...Array.from({ length: 7 }, (_, i) => ({
        id: `Case ${i + 1}`,
        title: `Colorado Case ${i + 1}`,
        ref: `[${i + 1}]`,
        court: "Colorado Court of Appeals",
        type: "caselaw",
      })),
      ...Array.from({ length: 5 }, (_, i) => ({
        id: `C.R.S. § 18-12-${100 + i}`,
        title: `Statute ${i + 1}`,
        ref: `[${i + 8}]`,
        type: "statute",
      })),
    ];

    const pins = spreadPins(cites);
    expect(pins).toHaveLength(12);
    expect(new Set(pins.map((p) => p.key)).size).toBe(12);

    const denver: [number, number] = [-104.9897, 39.7393];
    const boulder: [number, number] = [-105.2705, 40.015];
    for (const pin of pins) {
      expect(dist(pin.lngLat, denver)).toBeLessThan(0.28);
      expect(dist(pin.lngLat, boulder)).toBeGreaterThan(0.1);
    }

    let minPair = Infinity;
    for (let i = 0; i < pins.length; i += 1) {
      for (let j = i + 1; j < pins.length; j += 1) {
        minPair = Math.min(minPair, dist(pins[i].lngLat, pins[j].lngLat));
      }
    }
    expect(minPair).toBeGreaterThanOrEqual(0.06);
  });

  it("spreads 12 Texas Supreme Court authorities cleanly around Austin", () => {
    const cites: Citation[] = Array.from({ length: 12 }, (_, i) => ({
      id: `TX Case ${i + 1}`,
      title: `Texas Case ${i + 1}`,
      ref: `[${i + 1}]`,
      court: "Texas Supreme Court",
    }));
    const pins = spreadPins(cites);
    expect(pins).toHaveLength(12);
    const austin: [number, number] = [-97.74, 30.275];
    for (const pin of pins) {
      expect(dist(pin.lngLat, austin)).toBeLessThan(0.26);
    }
  });

  it("keeps authorities in distinct counties at their exact county coordinates", () => {
    const cites: Citation[] = [
      { id: "Boulder Case", court: "Colorado Court of Appeals", passage: "District Court of Boulder County." },
      { id: "El Paso Case", court: "Colorado Court of Appeals", passage: "District Court of El Paso County." },
      { id: "Mesa Case", court: "Colorado Court of Appeals", passage: "District Court of Mesa County." },
    ];
    const pins = spreadPins(cites);
    expect(pins.map((p) => p.lngLat)).toEqual([
      [-105.2705, 40.015],
      [-104.8214, 38.8339],
      [-108.5506, 39.0639],
    ]);
  });
});

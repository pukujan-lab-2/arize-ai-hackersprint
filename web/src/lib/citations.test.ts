import { describe, expect, it } from "vitest";
import { fipsForJurisdiction, locate, stateFipsOf } from "./citations";

describe("locate", () => {
  it("keeps Colorado county and judicial district resolution", () => {
    const boulder = locate({
      id: "People v. Test, 500 P.3d 1",
      court: "Colorado Court of Appeals",
      passage: "Appeal from the District Court of Boulder County.",
    });
    expect(boulder.key).toBe("c:boulder");
    expect(boulder.cat).toBe("county");
    expect(boulder.label).toContain("Boulder County");

    const jd = locate({
      id: "People v. District, 501 P.3d 2",
      court: "Supreme Court of Colorado",
      passage: "Review from the 4th Judicial District.",
    });
    expect(jd.key).toBe("c:el paso");
    expect(jd.cat).toBe("county");
  });

  it("pins counties across all 9 newly expanded states", () => {
    const cases: Array<[string, string, string, string]> = [
      ["California Supreme Court", "On review from the Superior Court of Los Angeles County.", "c:california:los angeles", "Los Angeles County, California"],
      ["New York Court of Appeals", "Appeal from the Supreme Court, Kings County.", "c:new york:kings", "Kings County, New York"],
      ["Texas Supreme Court", "On petition from Harris County District Court.", "c:texas:harris", "Harris County, Texas"],
      ["Supreme Court of Florida", "Appeal from the Circuit Court of Miami-Dade County.", "c:florida:miami-dade", "Miami-Dade County, Florida"],
      ["Utah Supreme Court", "Appeal from the District Court of Salt Lake County.", "c:utah:salt lake", "Salt Lake County, Utah"],
      ["Wyoming Supreme Court", "Appeal from the District Court of Laramie County.", "c:wyoming:laramie", "Laramie County, Wyoming"],
      ["New Mexico Supreme Court", "Appeal from the District Court of Bernalillo County.", "c:new mexico:bernalillo", "Bernalillo County, New Mexico"],
      ["Supreme Court of Kansas", "Appeal from Sedgwick County District Court.", "c:kansas:sedgwick", "Sedgwick County, Kansas"],
      ["Supreme Court of Oklahoma", "Certiorari to the District Court of Oklahoma County.", "c:oklahoma:oklahoma", "Oklahoma County, Oklahoma"],
    ];

    for (const [court, passage, expectedKey, expectedPrefix] of cases) {
      const loc = locate({ id: "Test v. Case", court, passage });
      expect(loc.key).toBe(expectedKey);
      expect(loc.cat).toBe("county");
      expect(loc.label).toContain(expectedPrefix);
    }
  });

  it("falls back to state capital as state category when no county is named", () => {
    const loc = locate({
      id: "Example v. State",
      court: "California Supreme Court",
      passage: "A general statewide statutory holding with no trial county mentioned.",
    });
    expect(loc.key).toBe("st:california");
    expect(loc.cat).toBe("state");
  });

  it("keeps federal statutes, regulations, and district courts categorized as federal", () => {
    expect(locate({ id: "28 U.S.C. § 1332", title: "Diversity of citizenship", type: "statute" }).cat).toBe("federal");
    expect(locate({ id: "16 C.F.R. § 312.5", title: "Parental consent", type: "regulation" }).cat).toBe("federal");
    expect(locate({ id: "Doe v. Roe", court: "U.S. District Court for the Northern District of California" }).cat).toBe("federal");
  });
});

describe("stateFipsOf", () => {
  it("maps state jurisdiction codes and pins to the matching Census state FIPS code", () => {
    expect(fipsForJurisdiction("us-ok")).toBe("40");
    expect(fipsForJurisdiction("us-tx")).toBe("48");
    expect(fipsForJurisdiction("us-co")).toBe("08");
    expect(fipsForJurisdiction("us")).toBeNull();
    expect(fipsForJurisdiction("us-fed-10")).toBeNull();

    expect(stateFipsOf({ id: "Adams v. State", court: "Supreme Court of Oklahoma", jurisdiction: "us-ok" })).toBe("40");
    expect(stateFipsOf({ id: "Hughey v. Co.", court: "Texas Supreme Court" })).toBe("48");
    expect(stateFipsOf({ id: "C.R.S. § 18-12-204", type: "statute" })).toBe("08");
    expect(
      stateFipsOf({
        id: "State v. Hyde",
        court: "Supreme Court of Oklahoma",
        passage: "Appeal from Osage County District Court.",
      }),
    ).toBe("40");
    expect(stateFipsOf({ id: "Doe v. Roe", court: "Supreme Court of the United States" })).toBeNull();
    expect(stateFipsOf({ id: "12 C.F.R. § 1006.18", type: "regulation", jurisdiction: "us" })).toBeNull();
  });
});

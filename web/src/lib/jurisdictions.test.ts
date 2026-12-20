import { describe, expect, it } from "vitest";
import {
  COVERED_JURISDICTIONS,
  UNLOADED_STATES,
  countiesForJurisdiction,
  detectJurisdictionInText,
  formatCount,
  needsStateClarification,
  sumCountsFor,
} from "./jurisdictions";
import { QUESTION_GROUPS, groupQuestions, popularQuestions, questionsForJurisdiction } from "./questions";

describe("jurisdictions helper", () => {
  it("lists Federal plus 10 covered states and all remaining states as coming soon", () => {
    expect(COVERED_JURISDICTIONS).toHaveLength(11);
    expect(COVERED_JURISDICTIONS[0].code).toBe("us");
    expect(UNLOADED_STATES.length).toBeGreaterThanOrEqual(40);
    expect(UNLOADED_STATES.some((s) => s.code === "us-vt")).toBe(true);
    expect(UNLOADED_STATES.some((s) => s.code === "us-tx")).toBe(false);
  });

  it("loads county lists for Colorado and other covered states", () => {
    const co = countiesForJurisdiction("us-co");
    expect(co.length).toBe(64);
    expect(co).toContain("Boulder");
    const tx = countiesForJurisdiction("us-tx");
    expect(tx.length).toBeGreaterThan(200);
    expect(tx).toContain("Travis");
    expect(countiesForJurisdiction("us")).toEqual([]);
    expect(countiesForJurisdiction("auto")).toEqual([]);
  });

  it("detects states, statute prefixes, cities/counties, and federal topics", () => {
    expect(detectJurisdictionInText("Can I carry a gun in Texas?")?.code).toBe("us-tx");
    expect(detectJurisdictionInText("Can police search my car in Los Angeles?")?.code).toBe("us-ca");
    expect(detectJurisdictionInText("Eviction rules in NYC")?.code).toBe("us-ny");
    expect(detectJurisdictionInText("Search warrant dispute in Boulder County")).toMatchObject({
      code: "us-co",
      county: "Boulder",
    });
    expect(detectJurisdictionInText("What happens to my home if I file for bankruptcy?")).toMatchObject({
      code: "us",
      inferredFederal: true,
    });
    expect(detectJurisdictionInText("Fair use factors for copyright")).toMatchObject({
      code: "us",
      inferredFederal: true,
    });
    expect(detectJurisdictionInText("What does Fla. Stat. § 222.01 say?")?.code).toBe("us-fl");
    expect(detectJurisdictionInText("Is it ok if a friend holds my id?")).toBeNull();
  });

  it("asks for a state only on Auto for state-dependent questions without a location or federal topic", () => {
    expect(needsStateClarification("Is it legal to smoke weed?", "auto")).toBe(true);
    expect(needsStateClarification("Can I carry a gun without a license?", "auto")).toBe(true);
    expect(needsStateClarification("What happens if my landlord evicts me?", "auto")).toBe(true);

    // Already chosen state or federal
    expect(needsStateClarification("Is it legal to smoke weed?", "us-ny")).toBe(false);
    expect(needsStateClarification("Is it legal to smoke weed?", "us")).toBe(false);
    // Mentions state/city
    expect(needsStateClarification("Is it legal to smoke weed in New York?", "auto")).toBe(false);
    expect(needsStateClarification("Can police search my car in Austin?", "auto")).toBe(false);
    // Federal topic (must never ask which state!)
    expect(needsStateClarification("What happens to my home if I file for bankruptcy?", "auto")).toBe(false);
    // Greetings / off-topic
    expect(needsStateClarification("hello", "auto")).toBe(false);
    expect(needsStateClarification("what is the capital of France?", "auto")).toBe(false);
  });

  it("aggregates federal counts and formats them compactly", () => {
    const counts = { us: 2177, "us-fed-10": 500, "us-co": 41063 };
    expect(sumCountsFor("us", counts)).toBe(2677);
    expect(sumCountsFor("us-co", counts)).toBe(41063);
    expect(formatCount(41063)).toBe("41k");
    expect(formatCount(2677)).toBe("2.7k");
    expect(formatCount(220)).toBe("220");
  });
});

describe("jurisdiction-aware question bank", () => {
  it("keeps default tabs multi-jurisdiction and serves tailored questions per jurisdiction", () => {
    expect(QUESTION_GROUPS.length).toBeGreaterThanOrEqual(5);
    expect(popularQuestions(4)).toHaveLength(4);
    expect(groupQuestions("guns", 3)).toHaveLength(3);
    expect(questionsForJurisdiction("us", 5).some((q) => /bankruptcy/i.test(q))).toBe(true);
    expect(questionsForJurisdiction("us-tx", 4).every((q) => /texas/i.test(q))).toBe(true);
    expect(questionsForJurisdiction("us-ny", 4).every((q) => /new york/i.test(q))).toBe(true);
  });
});

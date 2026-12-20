// The question bank: plain multi-jurisdiction questions a person would actually ask, grouped by topic.
// When the user picks Federal or one of the 10 loaded states in the chooser, `questionsForJurisdiction`
// swaps in tailored starter questions for that jurisdiction.

export type QuestionGroup = { id: string; label: string; questions: string[] };

export const QUESTION_GROUPS: QuestionGroup[] = [
  {
    id: "federal",
    label: "Federal",
    questions: [
      "What happens to my home if I file for bankruptcy?",
      "What are the four fair use factors under federal copyright law?",
      "What does federal law require under COPPA for children's online privacy?",
      "What counts as a violation of the Fair Debt Collection Practices Act?",
      "What are the federal recordkeeping requirements under 27 CFR Part 478?",
    ],
  },
  {
    id: "police",
    label: "Police and searches",
    questions: [
      "Can police search my car without a warrant in Colorado?",
      "What do California courts say about warrantless searches and seizures?",
      "What do Utah Supreme Court decisions say about search warrant disputes?",
      "Can evidence from an illegal traffic stop be used against me in New York?",
      "Do I have to let police into my home in Texas?",
    ],
  },
  {
    id: "guns",
    label: "Guns",
    questions: [
      "Is it legal to carry a gun without a license in Colorado?",
      "Where is it illegal to carry a firearm in Texas?",
      "What do Florida courts say about carrying a concealed firearm?",
      "What are the firearm restrictions in New York?",
    ],
  },
  {
    id: "home",
    label: "Home and debt",
    questions: [
      "What are the homestead foreclosure protections in Texas?",
      "How does Oklahoma protect a family homestead from creditors?",
      "What are a tenant's rights during an eviction in Florida?",
      "What happens to a security deposit in California?",
      "Can creditors take my house in Colorado?",
    ],
  },
  {
    id: "life",
    label: "Work, family, and weed",
    questions: [
      "Is it legal to smoke weed in New York?",
      "What counts as wrongful termination in Texas?",
      "How do Kansas courts handle child custody disputes?",
      "What are the DUI penalties and stop rules in Wyoming?",
      "What consumer protection rules apply to scams in New Mexico?",
    ],
  },
  {
    id: "deeper",
    label: "Deeper questions",
    questions: [
      "Does a severed mineral estate keep the Colorado homestead exemption?",
      "Are the proceeds of a homestead sale still exempt in a savings account in Colorado?",
      "How does a bankruptcy estate treat a recorded homestead exemption under 11 U.S.C. § 522?",
      "Who gets water first when two ranchers disagree in Colorado?",
    ],
  },
];

export const JURISDICTION_QUESTIONS: Record<string, string[]> = {
  us: [
    "What happens to my home if I file for bankruptcy?",
    "What are the four fair use factors under federal copyright law?",
    "What does federal law require under COPPA for children's online privacy?",
    "What are the federal recordkeeping requirements under 27 CFR Part 478?",
    "What counts as a violation of the Fair Debt Collection Practices Act?",
  ],
  "us-co": [
    "Can police search my car without a warrant in Colorado?",
    "Is it legal to carry a gun without a license in Colorado?",
    "What counts as motor vehicle theft in Colorado?",
    "Does a severed mineral estate keep the Colorado homestead exemption?",
    "Who gets water first when two ranchers disagree in Colorado?",
  ],
  "us-ca": [
    "What do California courts say about warrantless searches and seizures?",
    "What happens to a security deposit in California?",
    "What counts as wrongful termination in California?",
    "What do California courts say about marijuana possession or dispensaries?",
  ],
  "us-ny": [
    "Is it legal to smoke weed in New York?",
    "What are the firearm restrictions in New York?",
    "What are a tenant's rights during an eviction in New York?",
    "Can police search my car without a warrant in New York?",
  ],
  "us-tx": [
    "What are the homestead foreclosure protections in Texas?",
    "Where is it illegal to carry a firearm in Texas?",
    "What counts as wrongful termination in Texas?",
    "What do Texas courts say about landlord eviction notices?",
  ],
  "us-fl": [
    "What are a tenant's rights during an eviction in Florida?",
    "What do Florida courts say about carrying a concealed firearm?",
    "How do Florida courts handle homestead protections from creditors?",
    "What do Florida courts say about DUI traffic stops?",
  ],
  "us-ut": [
    "What do Utah Supreme Court decisions say about search warrant disputes?",
    "Can I get a DUI in Utah during a traffic stop?",
    "How do Utah courts handle child custody and divorce?",
    "What are consumer protection rules for fraud in Utah?",
  ],
  "us-wy": [
    "What do Wyoming courts say about DUI and traffic stops?",
    "What are the firearm carry rules in Wyoming?",
    "How do Wyoming courts handle landlord and tenant disputes?",
    "What do Wyoming courts say about divorce and property division?",
  ],
  "us-nm": [
    "What consumer protection rules apply to scams in New Mexico?",
    "What do New Mexico courts say about warrantless vehicle searches?",
    "What are the marijuana laws reflected in New Mexico court decisions?",
    "How do New Mexico courts handle wrongful termination claims?",
  ],
  "us-ks": [
    "How do Kansas courts handle child custody disputes?",
    "What do Kansas courts say about DUI stops and probable cause?",
    "What are the eviction rules in Kansas court decisions?",
    "What do Kansas courts say about firearm possession?",
  ],
  "us-ok": [
    "How does Oklahoma protect a family homestead from creditors?",
    "What do Oklahoma courts say about cannabis and marijuana charges?",
    "What are the self-defense and firearm rules in Oklahoma?",
    "What do Oklahoma courts say about unpaid wages and firing?",
  ],
};

/** A fresh random handful across every group except the deeper ones, so the first cards span jurisdictions. */
export function popularQuestions(count = 4, random: () => number = Math.random): string[] {
  const easy = QUESTION_GROUPS.filter((group) => group.id !== "deeper");
  const picks = easy.map((group) => group.questions[Math.floor(random() * group.questions.length)]);
  const rest = easy.flatMap((group) => group.questions).filter((question) => !picks.includes(question));
  while (picks.length < count && rest.length) picks.push(rest.splice(Math.floor(random() * rest.length), 1)[0]);
  return shuffle(picks, random).slice(0, count);
}

/** `count` questions from one group, in a random order. */
export function groupQuestions(id: string, count = 4, random: () => number = Math.random): string[] {
  const group = QUESTION_GROUPS.find((item) => item.id === id);
  return group ? shuffle(group.questions, random).slice(0, count) : [];
}

/** Tailored starter questions when a specific jurisdiction (Federal or a covered state) is selected. */
export function questionsForJurisdiction(code: string, count = 4, random: () => number = Math.random): string[] {
  const list = JURISDICTION_QUESTIONS[code];
  if (!list || !list.length) return popularQuestions(count, random);
  return shuffle(list, random).slice(0, count);
}

function shuffle<T>(items: T[], random: () => number): T[] {
  const out = [...items];
  for (let i = out.length - 1; i > 0; i -= 1) {
    const j = Math.floor(random() * (i + 1));
    [out[i], out[j]] = [out[j], out[i]];
  }
  return out;
}

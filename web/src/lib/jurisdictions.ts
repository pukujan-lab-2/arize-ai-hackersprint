// Client-side jurisdiction catalog, auto-detection hints, county lookup, and clarification trigger.
// Mirrors `app/jurisdiction.py` so the chooser pill updates instantly as the user types or submits.

import { COLORADO_COUNTIES } from "./citations";
import { STATE_COUNTIES } from "./stateCounties";

export type JurisdictionOption = {
  code: string;
  label: string;
  stateKey?: string;
};

export const COVERED_JURISDICTIONS: JurisdictionOption[] = [
  { code: "us", label: "Federal" },
  { code: "us-co", label: "Colorado", stateKey: "colorado" },
  { code: "us-ca", label: "California", stateKey: "california" },
  { code: "us-ny", label: "New York", stateKey: "new york" },
  { code: "us-tx", label: "Texas", stateKey: "texas" },
  { code: "us-fl", label: "Florida", stateKey: "florida" },
  { code: "us-ut", label: "Utah", stateKey: "utah" },
  { code: "us-wy", label: "Wyoming", stateKey: "wyoming" },
  { code: "us-nm", label: "New Mexico", stateKey: "new mexico" },
  { code: "us-ks", label: "Kansas", stateKey: "kansas" },
  { code: "us-ok", label: "Oklahoma", stateKey: "oklahoma" },
];

export const UNLOADED_STATES: JurisdictionOption[] = [
  { code: "us-al", label: "Alabama" },
  { code: "us-ak", label: "Alaska" },
  { code: "us-az", label: "Arizona" },
  { code: "us-ar", label: "Arkansas" },
  { code: "us-ct", label: "Connecticut" },
  { code: "us-de", label: "Delaware" },
  { code: "us-dc", label: "District of Columbia" },
  { code: "us-ga", label: "Georgia" },
  { code: "us-hi", label: "Hawaii" },
  { code: "us-id", label: "Idaho" },
  { code: "us-il", label: "Illinois" },
  { code: "us-in", label: "Indiana" },
  { code: "us-ia", label: "Iowa" },
  { code: "us-ky", label: "Kentucky" },
  { code: "us-la", label: "Louisiana" },
  { code: "us-me", label: "Maine" },
  { code: "us-md", label: "Maryland" },
  { code: "us-ma", label: "Massachusetts" },
  { code: "us-mi", label: "Michigan" },
  { code: "us-mn", label: "Minnesota" },
  { code: "us-ms", label: "Mississippi" },
  { code: "us-mo", label: "Missouri" },
  { code: "us-mt", label: "Montana" },
  { code: "us-ne", label: "Nebraska" },
  { code: "us-nv", label: "Nevada" },
  { code: "us-nh", label: "New Hampshire" },
  { code: "us-nj", label: "New Jersey" },
  { code: "us-nc", label: "North Carolina" },
  { code: "us-nd", label: "North Dakota" },
  { code: "us-oh", label: "Ohio" },
  { code: "us-or", label: "Oregon" },
  { code: "us-pa", label: "Pennsylvania" },
  { code: "us-ri", label: "Rhode Island" },
  { code: "us-sc", label: "South Carolina" },
  { code: "us-sd", label: "South Dakota" },
  { code: "us-tn", label: "Tennessee" },
  { code: "us-vt", label: "Vermont" },
  { code: "us-va", label: "Virginia" },
  { code: "us-wa", label: "Washington" },
  { code: "us-wv", label: "West Virginia" },
  { code: "us-wi", label: "Wisconsin" },
];

const ALL_BY_CODE = new Map<string, JurisdictionOption>(
  [...COVERED_JURISDICTIONS, ...UNLOADED_STATES].map((opt) => [opt.code, opt]),
);

const COVERED_CODES = new Set(COVERED_JURISDICTIONS.map((opt) => opt.code));

export function isCoveredJurisdiction(code: string | null | undefined): boolean {
  return !!code && COVERED_CODES.has(code);
}

export function jurisdictionLabel(code: string | null | undefined): string {
  if (!code || code === "auto") return "Auto";
  if (code === "us") return "Federal";
  if (code.startsWith("us-fed-")) return `Federal (${code.slice(7).toUpperCase()} Cir.)`;
  return ALL_BY_CODE.get(code)?.label ?? code;
}

function titleCaseCounty(name: string): string {
  return name.replace(/\b([a-z])/g, (_, ch: string) => ch.toUpperCase());
}

/** Sorted title-cased county names for a covered state; empty for Auto, Federal, or unloaded states. */
export function countiesForJurisdiction(code: string | null | undefined): string[] {
  if (!code || code === "auto" || code === "us") return [];
  if (code === "us-co") return COLORADO_COUNTIES.map(titleCaseCounty).sort((a, b) => a.localeCompare(b));
  const key = ALL_BY_CODE.get(code)?.stateKey;
  if (!key || !STATE_COUNTIES[key]) return [];
  return Object.keys(STATE_COUNTIES[key])
    .map(titleCaseCounty)
    .sort((a, b) => a.localeCompare(b));
}

export function sumCountsFor(code: string, counts: Record<string, number>): number | undefined {
  if (!Object.keys(counts).length) return undefined;
  if (code === "us") {
    let total = 0;
    for (const [k, v] of Object.entries(counts)) {
      if (k === "us" || k.startsWith("us-fed-")) total += v;
    }
    return total || undefined;
  }
  return counts[code];
}

export function formatCount(count: number | undefined): string {
  if (count === undefined || !Number.isFinite(count) || count <= 0) return "";
  if (count >= 1000) return `${(count / 1000).toFixed(count >= 10000 ? 0 : 1)}k`;
  return count.toLocaleString();
}

export type DetectedJurisdiction = {
  code: string;
  label: string;
  county?: string;
  inferredFederal?: boolean;
};

const ESC = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

const STATE_NAME_PATTERNS: Array<{ re: RegExp; code: string; label: string }> = [...COVERED_JURISDICTIONS, ...UNLOADED_STATES]
  .filter((opt) => opt.code !== "us")
  .sort((a, b) => b.label.length - a.label.length)
  .map((opt) => ({
    re: new RegExp(`\\b${ESC(opt.label)}\\b`, "i"),
    code: opt.code,
    label: opt.label,
  }));

const STATUTE_PREFIX_PATTERNS: Array<{ re: RegExp; code: string }> = [
  { re: /\bC\.?\s*R\.?\s*S\.?\b/, code: "us-co" },
  { re: /\bCal\.?\s*(?:Civ|Penal|Bus\.?\s*&\s*Prof|Lab|Gov'?t|Evid)\.?\s*Code\b/i, code: "us-ca" },
  { re: /\bN\.?\s*Y\.?\s*(?:Penal|Civ|Gen\.?\s*Bus|Lab|Real\s+Prop)\.?\s*Law\b|\bN\.?\s*Y\.?\s*C\.?P\.?L\.?R\.?\b/i, code: "us-ny" },
  { re: /\bTex\.?\s*(?:Penal|Civ\.?\s*Prac|Prop|Fam|Gov'?t|Bus)\.?\s*Code\b/i, code: "us-tx" },
  { re: /\bFla\.?\s*Stat\.?(?=\s|$|§|\d)/i, code: "us-fl" },
  { re: /\bUtah\s+Code\b/i, code: "us-ut" },
  { re: /\bWyo\.?\s*Stat\.?(?=\s|$|§|\d)/i, code: "us-wy" },
  { re: /\bN\.?\s*M\.?\s*Stat\.?(?=\s|$|§|\d)/i, code: "us-nm" },
  { re: /\bKan\.?\s*Stat\.?(?=\s|$|§|\d)/i, code: "us-ks" },
  { re: /\bOkla\.?\s*Stat\.?(?=\s|$|§|\d)/i, code: "us-ok" },
];

const FEDERAL_RE =
  /\b(?:federal|u\.s\.c\.?|c\.f\.r\.?|cfr|scotus|u\.s\.\s+supreme\s+court|united\s+states\s+code|atf|ecfr|(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|d\.c\.|federal)\s+circuit)\b/i;

const FEDERAL_TOPICS_RE =
  /\b(?:bankruptcy|chapter\s+(?:7|11|13)|automatic\s+stay|copyrights?|fair\s+use|dmca|coppa|fdcpa|fair\s+debt\s+collection|fcra|title\s+vii|flsa|fmla|sherman\s+act|antitrust|foia|freedom\s+of\s+information|diversity\s+jurisdiction|federal\s+question|habeas\s+corpus|section\s+1983|wiretap\s+act|cfaa)\b/i;

const CITY_COUNTY_HINTS: Record<string, string[]> = {
  "us-co": [
    "colorado springs",
    "fort collins",
    "grand junction",
    "steamboat springs",
    "boulder county",
    "eagle county",
    "mesa county",
    "garfield county",
    "boulder",
    "denver",
    "pueblo",
    "aspen",
    "arapahoe",
    "larimer",
    "broomfield",
    "pitkin",
  ],
  "us-ca": [
    "los angeles",
    "san francisco",
    "san diego",
    "san jose",
    "sacramento",
    "oakland",
    "fresno",
    "long beach",
    "santa monica",
    "beverly hills",
    "alameda county",
    "santa clara",
    "marin county",
  ],
  "us-ny": [
    "new york city",
    "staten island",
    "suffolk county",
    "nassau county",
    "kings county",
    "manhattan",
    "brooklyn",
    "queens",
    "bronx",
    "nyc",
    "buffalo",
    "albany",
    "syracuse",
    "yonkers",
    "westchester",
  ],
  "us-tx": [
    "san antonio",
    "fort worth",
    "harris county",
    "travis county",
    "bexar county",
    "tarrant county",
    "collin county",
    "houston",
    "dallas",
    "austin",
  ],
  "us-fl": [
    "fort lauderdale",
    "st. petersburg",
    "boca raton",
    "palm beach",
    "hillsborough county",
    "duval county",
    "miami-dade",
    "jacksonville",
    "tallahassee",
    "miami",
    "orlando",
    "tampa",
    "broward",
    "pinellas",
  ],
  "us-ut": ["salt lake city", "salt lake", "park city", "st. george", "utah county", "davis county", "weber county", "provo", "ogden"],
  "us-wy": ["jackson hole", "rock springs", "teton county", "sheridan county", "cheyenne", "casper", "laramie", "gillette", "natrona"],
  "us-nm": ["albuquerque", "santa fe", "las cruces", "sandoval county", "bernalillo", "dona ana", "doña ana"],
  "us-ks": ["overland park", "kansas city, ks", "johnson county, ks", "sedgwick county", "shawnee county", "wichita", "topeka", "olathe"],
  "us-ok": ["oklahoma city", "broken arrow", "tulsa county", "cleveland county", "oklahoma county", "tulsa", "edmond"],
};

const CITY_COUNTY_PATTERNS: Array<{ re: RegExp; code: string; place: string }> = Object.entries(CITY_COUNTY_HINTS)
  .flatMap(([code, places]) => places.map((place) => ({ re: new RegExp(`\\b${ESC(place)}\\b`, "i"), code, place })))
  .sort((a, b) => b.place.length - a.place.length);

export function detectJurisdictionInText(text: string): DetectedJurisdiction | null {
  const input = text || "";
  for (const item of STATE_NAME_PATTERNS) {
    if (item.re.test(input)) return { code: item.code, label: item.label };
  }
  for (const item of STATUTE_PREFIX_PATTERNS) {
    if (item.re.test(input)) return { code: item.code, label: jurisdictionLabel(item.code) };
  }
  if (FEDERAL_RE.test(input)) return { code: "us", label: "Federal" };
  for (const item of CITY_COUNTY_PATTERNS) {
    if (item.re.test(input)) {
      const county = item.place.endsWith(" county")
        ? titleCaseCounty(item.place.slice(0, -7))
        : undefined;
      return { code: item.code, label: jurisdictionLabel(item.code), county };
    }
  }
  if (FEDERAL_TOPICS_RE.test(input)) return { code: "us", label: "Federal", inferredFederal: true };
  return null;
}

const GREETING_RE = /^(?:hi|hello|hey|thanks|thank you|ok|okay|yo|sup|good morning|good afternoon|test|testing)[\s!.?]*$/i;

const STATE_DEPENDENT_TOPIC_RE =
  /\b(?:guns?|firearms?|handguns?|pistols?|rifles?|concealed\s+carry|carry\s+(?:a\s+)?(?:gun|firearm)|gun\s+licen[cs]e|weed|pot|marijuana|cannabis|thc|dispensar(?:y|ies)|evict(?:ed|ion)?|landlord|tenants?|security\s+deposit|rent\s+increase|homestead|divorce|alimony|spousal\s+support|child\s+custody|dui|dwi|drunk\s+driv(?:ing|er)|traffic\s+stop|pulled\s+over|search\s+my\s+car|car\s+search|search\s+warrant|warrantless\s+search|probable\s+cause|motor\s+vehicle\s+theft|joyrid(?:e|ing)|stolen\s+car|water\s+rights?|ranchers?|wrongful\s+termination|fired|laid\s+off|unpaid\s+wages|paycheck|adverse\s+possession|squatters?)\b/i;

/**
 * True only when the user is on Auto, asked a state-dependent legal question, and named no state,
 * city, county, statute prefix, or federal topic. Never prompts on greetings, off-topic, or federal law.
 */
export function needsStateClarification(question: string, selectedJurisdiction: string): boolean {
  if (selectedJurisdiction && selectedJurisdiction !== "auto") return false;
  const trimmed = (question || "").trim();
  if (!trimmed || GREETING_RE.test(trimmed)) return false;
  if (trimmed.split(/\s+/).length < 3) return false;
  if (detectJurisdictionInText(trimmed)) return false;
  return STATE_DEPENDENT_TOPIC_RE.test(trimmed);
}

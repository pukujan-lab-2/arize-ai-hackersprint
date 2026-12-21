// Compact jurisdiction + optional county chooser pill sitting right above the chat composer.
// Shows Auto (default), Federal, the 10 loaded states with live authority counts, and dimmed
// "Coming soon" states. When a covered state is selected, reveals a searchable County pill.

import { useMemo, useState } from "react";
import { Check, ChevronDown, FileCheck2, Globe, Landmark, MapPin, Search, X } from "lucide-react";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  COVERED_JURISDICTIONS,
  UNLOADED_STATES,
  countiesForJurisdiction,
  formatCount,
  isCoveredJurisdiction,
  jurisdictionLabel,
  sumCountsFor,
} from "@/lib/jurisdictions";
import { cn } from "@/lib/utils";

type JurisdictionBarProps = {
  jurisdiction: string;
  county: string | null;
  counts: Record<string, number>;
  autoSwitched?: boolean;
  onChangeJurisdiction: (code: string) => void;
  onChangeCounty: (county: string | null) => void;
  onOpenIntake?: () => void;
};

export default function JurisdictionBar({
  jurisdiction,
  county,
  counts,
  autoSwitched = false,
  onChangeJurisdiction,
  onChangeCounty,
  onOpenIntake,
}: JurisdictionBarProps) {
  const [jurOpen, setJurOpen] = useState(false);
  const [jurSearch, setJurSearch] = useState("");
  const [countyOpen, setCountyOpen] = useState(false);
  const [countySearch, setCountySearch] = useState("");

  const label = jurisdictionLabel(jurisdiction);
  const activeCount = jurisdiction !== "auto" ? formatCount(sumCountsFor(jurisdiction, counts)) : "";
  const isStateSelected = jurisdiction !== "auto" && jurisdiction !== "us" && isCoveredJurisdiction(jurisdiction);
  const counties = useMemo(() => (isStateSelected ? countiesForJurisdiction(jurisdiction) : []), [isStateSelected, jurisdiction]);

  const query = jurSearch.trim().toLowerCase();
  const filteredCovered = useMemo(
    () => COVERED_JURISDICTIONS.filter((opt) => !query || opt.label.toLowerCase().includes(query)),
    [query],
  );
  const filteredUnloaded = useMemo(
    () => UNLOADED_STATES.filter((opt) => !query || opt.label.toLowerCase().includes(query)),
    [query],
  );

  const cQuery = countySearch.trim().toLowerCase();
  const filteredCounties = useMemo(
    () => counties.filter((name) => !cQuery || name.toLowerCase().includes(cQuery)).slice(0, 120),
    [counties, cQuery],
  );

  const Icon = jurisdiction === "auto" ? Globe : jurisdiction === "us" ? Landmark : MapPin;

  return (
    <div className="mb-2 flex flex-wrap items-center gap-1.5 px-1">
      <Popover
        open={jurOpen}
        onOpenChange={(open) => {
          setJurOpen(open);
          if (!open) setJurSearch("");
        }}
      >
        <PopoverTrigger asChild>
          <button
            type="button"
            aria-label="Choose jurisdiction"
            className={cn(
              "inline-flex h-7 items-center gap-1.5 rounded-full border px-2.5 text-xs font-medium transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring",
              jurisdiction === "auto"
                ? "border-border bg-card text-muted-foreground hover:bg-accent hover:text-foreground"
                : "border-foreground/25 bg-accent/70 text-foreground hover:bg-accent",
            )}
          >
            <Icon className="h-3.5 w-3.5 shrink-0" />
            <span>{label}</span>
            {activeCount && <span className="text-[11px] font-normal tabular-nums text-muted-foreground">{activeCount}</span>}
            <ChevronDown className="h-3 w-3 shrink-0 text-muted-foreground" />
          </button>
        </PopoverTrigger>
        <PopoverContent align="start" side="top" className="w-72 p-0">
          <div className="flex items-center gap-2 border-b border-border px-2.5 py-2">
            <Search className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
            <input
              type="text"
              value={jurSearch}
              onChange={(event) => setJurSearch(event.target.value)}
              placeholder="Search states or Federal…"
              aria-label="Filter jurisdictions"
              className="w-full bg-transparent text-xs text-foreground placeholder:text-muted-foreground focus-visible:outline-none"
            />
          </div>
          <div className="max-h-72 overflow-y-auto p-1">
            {(!query || "auto detect all".includes(query)) && (
              <button
                type="button"
                onClick={() => {
                  onChangeJurisdiction("auto");
                  setJurOpen(false);
                }}
                className={cn(
                  "flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs transition-colors hover:bg-accent",
                  jurisdiction === "auto" && "bg-accent/70 font-medium",
                )}
              >
                <Globe className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                <span className="min-w-0 flex-1 truncate">Auto</span>
                <span className="text-[11px] text-muted-foreground">Detect</span>
                {jurisdiction === "auto" && <Check className="h-3.5 w-3.5 shrink-0 text-foreground" />}
              </button>
            )}

            {filteredCovered.length > 0 && (
              <div className="mt-1 space-y-0.5">
                {filteredCovered.map((opt) => {
                  const selected = jurisdiction === opt.code;
                  const countText = formatCount(sumCountsFor(opt.code, counts));
                  const OptIcon = opt.code === "us" ? Landmark : MapPin;
                  return (
                    <button
                      key={opt.code}
                      type="button"
                      onClick={() => {
                        onChangeJurisdiction(opt.code);
                        setJurOpen(false);
                      }}
                      className={cn(
                        "flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs transition-colors hover:bg-accent",
                        selected && "bg-accent/70 font-medium",
                      )}
                    >
                      <OptIcon className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                      <span className="min-w-0 flex-1 truncate">{opt.label}</span>
                      {countText && <span className="text-[11px] tabular-nums text-muted-foreground">{countText}</span>}
                      {selected && <Check className="h-3.5 w-3.5 shrink-0 text-foreground" />}
                    </button>
                  );
                })}
              </div>
            )}

            {filteredUnloaded.length > 0 && (
              <>
                <div className="my-1.5 border-t border-border px-2 pt-1.5 text-[10px] font-medium uppercase tracking-wide text-muted-foreground/80">
                  Coming soon
                </div>
                <div className="space-y-0.5">
                  {filteredUnloaded.map((opt) => (
                    <div
                      key={opt.code}
                      aria-disabled="true"
                      className="flex items-center gap-2 rounded-md px-2 py-1.5 text-xs text-muted-foreground/55"
                    >
                      <MapPin className="h-3.5 w-3.5 shrink-0 opacity-50" />
                      <span className="min-w-0 flex-1 truncate">{opt.label}</span>
                      <span className="text-[10px]">Coming soon</span>
                    </div>
                  ))}
                </div>
              </>
            )}

            {!filteredCovered.length && !filteredUnloaded.length && (
              <p className="px-2 py-3 text-center text-xs text-muted-foreground">No matching jurisdiction.</p>
            )}
          </div>
        </PopoverContent>
      </Popover>

      {isStateSelected && counties.length > 0 && (
        <div className="inline-flex items-center">
          <Popover
            open={countyOpen}
            onOpenChange={(open) => {
              setCountyOpen(open);
              if (!open) setCountySearch("");
            }}
          >
            <PopoverTrigger asChild>
              <button
                type="button"
                aria-label="Choose county"
                className={cn(
                  "inline-flex h-7 items-center gap-1 border px-2.5 text-xs transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring",
                  county
                    ? "rounded-l-full border-foreground/25 bg-accent/70 font-medium text-foreground hover:bg-accent"
                    : "rounded-full border-border bg-card text-muted-foreground hover:bg-accent hover:text-foreground",
                )}
              >
                <span className="max-w-[10rem] truncate">{county ? `${county} County` : "County"}</span>
                {!county && <ChevronDown className="h-3 w-3 shrink-0 text-muted-foreground" />}
              </button>
            </PopoverTrigger>
            <PopoverContent align="start" side="top" className="w-64 p-0">
              <div className="flex items-center gap-2 border-b border-border px-2.5 py-2">
                <Search className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                <input
                  type="text"
                  value={countySearch}
                  onChange={(event) => setCountySearch(event.target.value)}
                  placeholder={`Search ${label} counties…`}
                  aria-label="Filter counties"
                  className="w-full bg-transparent text-xs text-foreground placeholder:text-muted-foreground focus-visible:outline-none"
                />
              </div>
              <div className="max-h-60 overflow-y-auto p-1">
                {county && (
                  <button
                    type="button"
                    onClick={() => {
                      onChangeCounty(null);
                      setCountyOpen(false);
                    }}
                    className="mb-0.5 flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs text-muted-foreground hover:bg-accent hover:text-foreground"
                  >
                    <X className="h-3 w-3 shrink-0" />
                    <span>All of {label}</span>
                  </button>
                )}
                {filteredCounties.map((name) => {
                  const selected = county?.toLowerCase() === name.toLowerCase();
                  return (
                    <button
                      key={name}
                      type="button"
                      onClick={() => {
                        onChangeCounty(name);
                        setCountyOpen(false);
                      }}
                      className={cn(
                        "flex w-full items-center justify-between gap-2 rounded-md px-2 py-1.5 text-left text-xs transition-colors hover:bg-accent",
                        selected && "bg-accent/70 font-medium",
                      )}
                    >
                      <span className="truncate">{name}</span>
                      {selected && <Check className="h-3.5 w-3.5 shrink-0 text-foreground" />}
                    </button>
                  );
                })}
                {!filteredCounties.length && (
                  <p className="px-2 py-3 text-center text-xs text-muted-foreground">No matching county.</p>
                )}
              </div>
            </PopoverContent>
          </Popover>
          {county && (
            <button
              type="button"
              onClick={() => onChangeCounty(null)}
              aria-label="Clear county"
              title="Clear county"
              className="inline-flex h-7 items-center rounded-r-full border border-l-0 border-foreground/25 bg-accent/70 px-1.5 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring"
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </div>
      )}

      {autoSwitched && jurisdiction !== "auto" && (
        <span className="rounded-full border border-border/70 bg-muted/60 px-2 py-0.5 text-[11px] text-muted-foreground">
          Auto-switched
        </span>
      )}

      {onOpenIntake && (
        <button
          type="button"
          onClick={onOpenIntake}
          aria-label="Check document pack"
          className="inline-flex h-7 items-center gap-1.5 rounded-full border border-border bg-card px-2.5 text-xs font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-ring sm:ml-auto"
        >
          <FileCheck2 className="h-3.5 w-3.5 shrink-0" />
          <span>Check files</span>
        </button>
      )}
    </div>
  );
}

/**
 * Loads real collected fares from public/data/observations.json (written by collector/collect.py).
 * If the file is missing or has no fares, the app stays on demo data.
 */
import type { FareObservation, SourceType } from "@/types";
import { addDays } from "@/utils/date";
import {
  AIRLINES,
  BASE_PERIOD,
  BASE_PERIOD_DAYS,
  CITIES,
  ROUTES,
  SIMULATED_SOURCE,
  SOURCE_DEFINITIONS,
  dataset,
  mulberry32,
  setRawObservations,
} from "./mockData";

/** [route, airline, source, observedDate, travelDate, advanceDays, fare|null, collectedAt, errorCode|null] */
type Row = [
  string,
  string,
  string,
  string,
  string,
  FareObservation["advanceDays"],
  number | null,
  string,
  string | null,
];
export interface LiveFile {
  routes: {
    id: string;
    origin: string;
    destination: string;
    originCity: string;
    destinationCity: string;
    trafficWeight: number;
  }[];
  obs: Row[];
}

const KNOWN_SOURCES: Record<string, { name: string; type: SourceType }> = {
  "src-travelpayouts": { name: "Aviasales Data API (Travelpayouts)", type: "ota" },
  "src-serpapi": { name: "Google Flights via SerpApi", type: "ota" },
  "src-ignav": { name: "Ignav fares API", type: "ota" },
  "src-amadeus": { name: "Amadeus Flight Offers (Enterprise)", type: "gds" },
  [SIMULATED_SOURCE]: { name: "Simulated history (not collected)", type: "feed" },
  "src-feed": { name: "Permitted partner feed (CSV)", type: "feed" },
};

/** Days of simulated history shown before the first real fare. Set to 0 for real fares only. */
const SIMULATED_HISTORY_DAYS = 120;

/** Invented fare moves so Shock Radar has examples; `ago` = days before the last collection date. */
const SIMULATED_SHOCKS = [
  { routeId: "DEL-BOM", airline: "", ago: 6, factor: 1.27 },
  { routeId: "MAA-DEL", airline: "QP", ago: 4, factor: 1.32 },
  { routeId: "DEL-BLR", airline: "AI", ago: 9, factor: 1.3 },
  { routeId: "BLR-HYD", airline: "6E", ago: 13, factor: 0.71 },
  { routeId: "DEL-CCU", airline: "IX", ago: 24, factor: 0.73 },
  { routeId: "BOM-BLR", airline: "6E", ago: 47, factor: 1.31 },
];

/** Simulates each real series (route x airline x window) backwards from its first real fare. */
export function simulateHistory(real: FareObservation[], days: number): FareObservation[] {
  const first = new Map<string, FareObservation>();
  let end = "";
  for (const o of real) {
    if (o.observedDate > end) end = o.observedDate;
    if (o.fare === null) continue;
    const k = `${o.routeId}|${o.airlineCode}|${o.advanceDays}`;
    const prev = first.get(k);
    if (!prev || o.collectedAt < prev.collectedAt) first.set(k, o);
  }
  const level = (ago: number, date: string) => {
    const weekday = new Date(`${date}T00:00:00Z`).getUTCDay();
    const weekend = weekday === 5 || weekday === 0 ? 0.03 : 0;
    return 1 - 0.09 * Math.min(ago / 35, 1) + 0.035 * Math.sin(ago / 9) + weekend;
  };
  const rand = mulberry32(26056);
  const out: FareObservation[] = [];
  for (const o of first.values()) {
    for (let ago = days; ago > 0; ago--) {
      const date = addDays(end, -ago);
      if (date >= o.observedDate) break;
      const shock = SIMULATED_SHOCKS.find(
        (s) =>
          s.ago === ago && s.routeId === o.routeId && (!s.airline || s.airline === o.airlineCode),
      );
      const noise = 1 + (rand() - 0.5) * 0.07;
      out.push({
        ...o,
        id: `sim-${out.length + 1}`,
        sourceId: SIMULATED_SOURCE,
        observedDate: date,
        travelDate: addDays(date, o.advanceDays),
        fare: Math.round(o.fare! * level(ago, date) * noise * (shock?.factor ?? 1)),
        collectedAt: `${date}T01:00:00+00:00`,
      });
    }
  }
  return out;
}

export function applyLiveData(file: LiveFile, historyDays = 0): boolean {
  if (!file?.obs?.some((o) => o[6] !== null)) return false;
  const real: FareObservation[] = file.obs.map((o, i) => ({
    id: `obs-${i + 1}`,
    routeId: o[0],
    airlineCode: o[1],
    sourceId: o[2],
    observedDate: o[3],
    travelDate: o[4],
    advanceDays: o[5],
    fare: o[6],
    currency: "INR",
    collectedAt: o[7],
    status: o[6] === null ? "failed" : "success",
    errorCode: o[8] ?? undefined,
  }));
  const simulated = simulateHistory(real, historyDays);
  const raw = [...simulated, ...real];
  const dates = raw.map((o) => o.observedDate).sort();
  const seen = (key: "routeId" | "airlineCode" | "sourceId") =>
    new Set(raw.filter((o) => o.fare !== null).map((o) => o[key]));
  const routeIds = seen("routeId");
  const airlineCodes = seen("airlineCode");

  for (const k of Object.keys(CITIES)) delete CITIES[k];
  const city = (code: string, name: string) => (CITIES[code] ??= { code, name });
  ROUTES.splice(
    0,
    ROUTES.length,
    ...file.routes
      .filter((r) => routeIds.has(r.id))
      .map((r) => ({
        id: r.id,
        origin: city(r.origin, r.originCity),
        destination: city(r.destination, r.destinationCity),
        distanceKm: 0,
        trafficWeight: r.trafficWeight,
      })),
  );
  AIRLINES.splice(0, AIRLINES.length, ...AIRLINES.filter((a) => airlineCodes.has(a.code)));
  const used = new Set(raw.map((o) => o.sourceId));
  SOURCE_DEFINITIONS.splice(
    0,
    SOURCE_DEFINITIONS.length,
    ...[...new Set([...Object.keys(KNOWN_SOURCES), ...used])].map((id) => ({
      id,
      name: KNOWN_SOURCES[id]?.name ?? `${id} (permitted feed)`,
      type: KNOWN_SOURCES[id]?.type ?? "airline",
      configured: used.has(id),
      failureRate: 0,
    })),
  );

  dataset.mode = "live";
  dataset.simulatedHistory = simulated.length > 0;
  dataset.start = dates[0];
  dataset.end = dates[dates.length - 1];
  const span = Math.round((Date.parse(dataset.end) - Date.parse(dataset.start)) / 86_400_000) + 1;
  Object.assign(BASE_PERIOD, {
    from: dataset.start,
    to: addDays(dataset.start, Math.min(BASE_PERIOD_DAYS, span) - 1),
  });
  setRawObservations(raw);
  return true;
}

let loading: Promise<boolean> | null = null;
export function loadLiveData(): Promise<boolean> {
  if (typeof window === "undefined") return Promise.resolve(false); // server render: demo until the browser loads the file
  return (loading ??= fetch(`${import.meta.env.BASE_URL}data/observations.json`)
    .then((r) => (r.ok ? r.json() : null))
    .then((f) => (f ? applyLiveData(f, SIMULATED_HISTORY_DAYS) : false))
    .catch(() => false));
}

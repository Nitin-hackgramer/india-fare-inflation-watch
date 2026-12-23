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
  SOURCE_DEFINITIONS,
  dataset,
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
  "src-feed": { name: "Permitted partner feed (CSV)", type: "feed" },
};

export function applyLiveData(file: LiveFile): boolean {
  if (!file?.obs?.some((o) => o[6] !== null)) return false;
  const raw: FareObservation[] = file.obs.map((o, i) => ({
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
    .then((f) => (f ? applyLiveData(f) : false))
    .catch(() => false));
}

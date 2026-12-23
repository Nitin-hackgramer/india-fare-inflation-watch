import { describe, expect, it } from "vitest";
import { applyLiveData, type LiveFile } from "@/services/data/liveData";
import { AIRLINES, ROUTES, dataset, generateRawObservations } from "@/services/data/mockData";
import { getDailyIndex } from "@/services/data/mockRepository";

const routes = [
  {
    id: "DEL-BOM",
    origin: "DEL",
    destination: "BOM",
    originCity: "Delhi",
    destinationCity: "Mumbai",
    trafficWeight: 0.6,
  },
  {
    id: "DEL-BLR",
    origin: "DEL",
    destination: "BLR",
    originCity: "Delhi",
    destinationCity: "Bengaluru",
    trafficWeight: 0.4,
  },
];

describe("applyLiveData", () => {
  it("stays on demo data when the file has no fares", () => {
    expect(applyLiveData({ routes, obs: [] })).toBe(false);
    expect(
      applyLiveData({
        routes,
        obs: [
          [
            "DEL-BOM",
            "6E",
            "src-feed",
            "2026-10-01",
            "2026-10-08",
            7,
            null,
            "2026-10-01T01:00:00Z",
            "HTTP_500",
          ],
        ],
      }),
    ).toBe(false);
    expect(dataset.mode).toBe("demo");
  });

  it("swaps registries to the collected data and builds an index from it", () => {
    const obs: LiveFile["obs"] = [];
    for (const [day, fare] of [
      ["2026-10-01", 5000],
      ["2026-10-02", 5500],
    ] as const)
      obs.push([
        "DEL-BOM",
        "6E",
        "src-travelpayouts",
        day,
        "2026-10-08",
        7,
        fare,
        `${day}T01:00:00Z`,
        null,
      ]);
    expect(applyLiveData({ routes, obs })).toBe(true);

    expect(dataset).toMatchObject({ mode: "live", start: "2026-10-01", end: "2026-10-02" });
    expect(ROUTES.map((r) => r.id)).toEqual(["DEL-BOM"]); // DEL-BLR had no fares
    expect(AIRLINES.map((a) => a.code)).toEqual(["6E"]);
    expect(generateRawObservations()).toHaveLength(2);
    const idx = getDailyIndex();
    expect(idx.map((p) => Math.round(p.value))).toEqual([95, 105]); // base = mean(5000, 5500)
  });
});

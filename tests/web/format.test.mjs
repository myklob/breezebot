// Run with: node --test tests/web/
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  ago, aqiFeel, compass, dayKey, dewPointFeel, fmtClock, fmtDate, fmtHourShort, fmtNum, fmtTemp, fmtTime,
  fmtWeekday, humanizeTimes,
} from "../../src/nightcool/web/static/js/format.js";

const EVENING = "2026-07-14T21:14:00-06:00";

test("times are shown on the house's clock, not the browser's", () => {
  assert.equal(fmtTime(EVENING, "America/Denver"), "9:14 PM");
  assert.equal(fmtTime(EVENING, "America/New_York"), "11:14 PM");
  assert.equal(fmtWeekday(EVENING, "America/Denver"), "Tuesday");
  // 11:14 PM Tuesday in Denver is already Wednesday in London.
  assert.equal(fmtWeekday(EVENING, "Europe/London"), "Wednesday");
  assert.equal(fmtDate(EVENING, "America/Denver"), "Tue, Jul 14");
  assert.notEqual(dayKey(EVENING, "America/Denver"), dayKey(EVENING, "Europe/London"));
});

test("an unknown time zone falls back instead of throwing", () => {
  assert.match(fmtTime(EVENING, "Not/AZone"), /^\d{1,2}:\d{2} [AP]M$/);
  assert.equal(fmtTime(null, "America/Denver"), "");
});

test("chart axis hours are short", () => {
  assert.equal(fmtHourShort(EVENING, "America/Denver"), "9p");
  assert.equal(fmtHourShort("2026-07-15T00:00:00-06:00", "America/Denver"), "12a");
  assert.equal(fmtHourShort("2026-07-15T12:00:00-06:00", "America/Denver"), "12p");
});

test("clock strings become 12-hour times", () => {
  assert.equal(fmtClock("07:30"), "7:30 AM");
  assert.equal(fmtClock("00:05"), "12:05 AM");
  assert.equal(fmtClock("12:00"), "12:00 PM");
  assert.equal(fmtClock("22:30"), "10:30 PM");
  assert.equal(fmtClock(null), "");
});

test("engine text has its 24-hour times rewritten, and nothing else", () => {
  assert.equal(
    humanizeTimes("Outdoor 69.0°F at 22:00, indoor 76.0°F (target 68°F). Close by 07:30."),
    "Outdoor 69.0°F at 10:00 PM, indoor 76.0°F (target 68°F). Close by 7:30 AM.",
  );
  assert.equal(humanizeTimes("Close Bedroom by 01:00 — rain chance 40%."), "Close Bedroom by 1:00 AM — rain chance 40%.");
  assert.equal(humanizeTimes("Indoor 64.0°F is at your 64°F comfort floor."), "Indoor 64.0°F is at your 64°F comfort floor.");
  assert.equal(humanizeTimes(null), "");
});

test("numbers and temperatures", () => {
  assert.equal(fmtNum(64.4), "64");
  assert.equal(fmtNum(2.5, 1), "2.5");
  assert.equal(fmtNum(null), "–");
  assert.equal(fmtTemp(76), "76");
  assert.equal(fmtTemp(76.5), "76.5");
  assert.equal(fmtTemp(76.2), "76");
  assert.equal(fmtTemp(undefined), "–");
});

test("compass points", () => {
  assert.equal(compass(0), "N");
  assert.equal(compass(290), "WNW");
  assert.equal(compass(359), "N");
  assert.equal(compass(-90), "W");
  assert.equal(compass(null), "");
});

test("relative times", () => {
  const now = new Date(EVENING).getTime();
  assert.equal(ago(EVENING, now), "just now");
  assert.equal(ago("2026-07-14T21:02:00-06:00", now), "12 min ago");
  assert.equal(ago("2026-07-14T18:14:00-06:00", now), "3 hr ago");
  assert.equal(ago("2026-07-13T21:14:00-06:00", now), "yesterday");
  assert.equal(ago("2026-07-10T21:14:00-06:00", now), "4 days ago");
  // A timestamp slightly in the future (clock skew) is not "-1 min ago".
  assert.equal(ago("2026-07-14T21:15:00-06:00", now), "just now");
});

test("how the air feels", () => {
  assert.deepEqual(dewPointFeel(51), { text: "dry", tone: "ok" });
  assert.deepEqual(dewPointFeel(70), { text: "oppressive", tone: "bad" });
  assert.equal(dewPointFeel(null).text, "no reading");
  assert.deepEqual(aqiFeel("good"), { text: "good", tone: "ok" });
  assert.deepEqual(aqiFeel("unhealthy for sensitive groups"), { text: "unhealthy for sensitive groups", tone: "warn" });
  assert.deepEqual(aqiFeel("hazardous"), { text: "hazardous", tone: "bad" });
  assert.equal(aqiFeel(null).text, "no reading");
});

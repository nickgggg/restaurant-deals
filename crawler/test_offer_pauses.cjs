const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const time = { instant: "2026-12-16T20:00:00Z" };
class TestDate extends Date {
  constructor(...args) { super(...(args.length ? args : [time.instant])); }
}
const context = vm.createContext({
  Date: TestDate,
  document: { querySelector: () => ({}) },
  localStorage: { getItem: () => null },
});
const app = fs.readFileSync(path.join(__dirname, "../docs/app.js"), "utf8");
const startup = app.indexOf("\nsearchEl.addEventListener");
assert.ok(startup > 0);
vm.runInContext(app.slice(0, startup), context);

const base = { restaurant: "Example Grill", city: "Huntington Beach", status: "active", categories: ["drink"] };
context.wine = {
  ...base, summary: "Wine Wednesday", applies_days: ["wednesday"], time_window: "All day",
  pauses: [{ start: "2026-11-24", end: "2027-01-01" }],
};
context.happyHour = { ...base, summary: "Happy Hour", applies_days: ["wednesday"] };
const check = (code, expected) => assert.equal(vm.runInContext(code, context), expected, code);

check("matchesFilters(wine)", false);
check("dealAvailableNow(wine)", false);
check("matchesFilters(happyHour)", true);
check("isOfferPaused(wine, new Date('2026-11-24T07:59:59Z'))", false);
check("isOfferPaused(wine, new Date('2026-11-24T08:00:00Z'))", true);
check("isOfferPaused(wine, new Date('2027-01-02T07:59:59Z'))", true);
check("isOfferPaused(wine, new Date('2027-01-02T08:00:00Z'))", false);
time.instant = "2027-01-06T20:00:00Z";
check("matchesFilters(wine)", true);
check("dealAvailableNow(wine)", true);
time.instant = "2027-01-07T20:00:00Z";
check("matchesFilters(wine)", false);
console.log("10 frontend pause assertions passed");

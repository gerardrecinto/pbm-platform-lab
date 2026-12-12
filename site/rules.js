// The same rules as app/adjudicator.py, for the walkthrough. scripts/parity.sh checks the two agree.
const MEMBERS = {M1001: {active: true}, M1002: {active: true}, M1003: {active: false}};
const FORMULARY = {
  "00000000101": {name: "Synthamet 500 mg", tier: 1, max: 90, pa: false},
  "00000000202": {name: "Fakeprazole 20 mg", tier: 2, max: 30, pa: false},
  "00000000303": {name: "Placebitol 10 mg", tier: 3, max: 30, pa: false},
  "00000000404": {name: "Specialtyzumab pen", tier: 4, max: 4, pa: true},
  "00000000505": {name: "Excludedol 5 mg", tier: 0, max: 30, pa: false},
};
const PRIOR_AUTHS = new Set(["M1002|00000000404"]);
const COPAY = {1: 5, 2: 20, 3: 45, 4: 90};
const MESSAGES = {65: "Patient Is Not Covered", 70: "Product/Service Not Covered", 75: "Prior Authorization Required", 76: "Plan Limitations Exceeded", 79: "Refill Too Soon"};
const GATES = ["Eligibility", "Formulary", "Prior auth", "Plan limits", "Refill timing"];

// Returns the gate index that stopped the claim (or -1 if paid) and the result.
function adjudicate(c, lastFill) {
  const m = MEMBERS[c.member_id], d = FORMULARY[c.ndc];
  const rej = (gate, code) => ({gate, result: {status: "rejected", reject_code: String(code), reject_message: MESSAGES[code]}});
  if (!m || !m.active) return rej(0, 65);
  if (!d || d.tier === 0) return rej(1, 70);
  if (d.pa && !PRIOR_AUTHS.has(c.member_id + "|" + c.ndc)) return rej(2, 75);
  if (!(c.quantity > 0) || !(c.days_supply > 0) || c.quantity > d.max) return rej(3, 76);
  const key = c.member_id + "|" + c.ndc, last = lastFill[key];
  if (last && c.date_of_service < last.date + Math.trunc(last.days * 0.75)) return rej(4, 79);
  lastFill[key] = {date: c.date_of_service, days: c.days_supply};
  return {gate: -1, result: {status: "paid", tier: d.tier, copay: COPAY[d.tier]}};
}
if (typeof module !== "undefined") module.exports = {adjudicate, GATES, FORMULARY};

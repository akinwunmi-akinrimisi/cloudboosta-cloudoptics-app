import words from './check-words.json'

// What the verification says it saw, by check code, in the API's own words: check-words.json
// holds the API's SAID and NOT_VERIFIED_SAID (recommendations/verification.py), and
// apps/api/tests/test_bill_rules_4c2.py fails when a code has no words or the two differ
// (review of #235, round 3: N-r3-1). {region} is the recommendation's Region.
const SAID: Record<string, string> = words.said
const NOT_VERIFIED: Record<string, string> = words.notVerified

function fill(text: string | undefined, region: string): string | null {
  return text === undefined ? null : text.replaceAll('{region}', region)
}

/** What the last check saw (null for a code without words). */
export function checkSaid(code: string, region: string): string | null {
  return fill(SAID[code], region)
}

/** Why a row marked done is not verified, for a code with a reason of its own. */
export function notVerifiedSaid(code: string, region: string): string | null {
  return fill(NOT_VERIFIED[code], region)
}

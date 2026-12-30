// The staff rate desk (ADR-010; PRD FR-FX-06 "days since update", FR-FX-07): Cloudoptics staff
// only, with MFA. The types are the API's (apps/api/src/cloudoptics/fx/routes.py StaffRates) field
// for field; the API's own test writes the capture that rates.test.ts checks them against.

/** A currency's latest manual rate (local currency per 1 USD) and its age. */
export interface StaffRate {
  currency: string
  /** Six places, a decimal string (never a float). */
  rate: string
  rateDate: string
  basis: 'official' | 'market'
  /** Working days (Monday to Friday, Lagos) after the rate's date, up to today; 0 from its date on. */
  workingDaysSinceUpdate: number
  /** More than `staleAfter` working days old: the rate owner is alerted (FR-FX-07). */
  stale: boolean
}

export interface StaffRates {
  /** Lagos's date the ages are counted to. */
  today: string
  staleAfter: number
  /** Every currency with a manual rate, by currency. */
  currencies: StaffRate[]
}

export interface RateDeskApi {
  listStaffRates(): Promise<StaffRates>
}

export const ratePath = {
  staff: () => '/v1/admin/fx/rates',
}

// The staff rate desk (ADR-010; PRD FR-FX-06 "days since update", FR-FX-07): Cloudoptics staff
// only, with MFA. The types are the API's (apps/api/src/cloudoptics/fx/routes.py StaffRates) field
// for field; the API's own test writes the capture that rates.test.ts checks them against.

/** The manual rate in force today for one currency and basis (local currency per 1 USD), and its
 * age. A rate dated after today is not in force yet, as in the rate lookup. */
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
  /** Each currency and basis with a manual rate in force, by currency then basis: a fresh
   * official rate does not hide a stale market rate. */
  rates: StaffRate[]
  /** Currency and basis pairs whose manual rates are all dated after `today`: none is in force
   * yet, so they are not in `rates`. */
  futureOnly: number
}

export interface RateDeskApi {
  listStaffRates(): Promise<StaffRates>
}

export const ratePath = {
  staff: () => '/v1/admin/fx/rates',
}

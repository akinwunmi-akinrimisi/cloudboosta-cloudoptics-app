// The staff pages' link names (plan Task 35). The support page (Staff.tsx) is in the first page's
// bundle for its banner and links to the deployment-advice staff pages, so only these words load
// with it; the rest of the staff words (words.ts) load with those lazy pages (PR #196 review).

export const STAFF_NAV = {
  nav: 'Staff pages',
  support: 'Support access',
  reviews: 'Reviews',
  builds: 'Build requests',
  acceptance: 'Acceptance',
  partners: 'Design partners',
  rates: 'Exchange rates',
}

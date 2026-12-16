// AWS group colours (ADR-023 §7 table): the only colours outside the Clear Ledger tokens.
//
// Each stroke is the tile fill of the package's own group icon (Icon-package_07312026, pinned by
// icons.test.ts); the AZ has no group icon, so its colour is the diagrams.net AWS 4 library's.
// They are used on outlines and group icons only: as label text they fail WCAG 1.4.3 (Region
// #00A4A6 is 3.06:1 on white), so box labels are drawn in --ink.

export type AwsGroupKey = 'aws_cloud' | 'account' | 'region' | 'vpc' | 'az' | 'subnet_public' | 'subnet_private' | 'asg'

export interface AwsGroupStyle {
  stroke: string
  /** A light tint inside the box (subnets), or none. Dark mode draws no fill. */
  fill: string | null
  dashed: boolean
}

export const AWS_GROUP: Record<AwsGroupKey, AwsGroupStyle> = {
  aws_cloud: { stroke: '#242F3E', fill: null, dashed: false },
  account: { stroke: '#E7157B', fill: null, dashed: false },
  region: { stroke: '#00A4A6', fill: null, dashed: true },
  vpc: { stroke: '#8C4FFF', fill: null, dashed: false },
  az: { stroke: '#147EBA', fill: null, dashed: true },
  subnet_public: { stroke: '#7AA116', fill: '#F2F6E8', dashed: false },
  subnet_private: { stroke: '#00A4A6', fill: '#E6F6F7', dashed: false },
  asg: { stroke: '#ED7100', fill: null, dashed: true },
}

/** A subnet whose route tables we couldn't read: grey and dashed, no AWS icon (A7). */
export const UNKNOWN_SUBNET: AwsGroupStyle = { stroke: '#7D8998', fill: null, dashed: true }

// The diagram's shapes: the server's Diagram (api/costmap.ts) and a laid-out drawing of it.
export type { BoxKind, Diagram, DiagramBox, DiagramEdge, DiagramNode, Provenance } from '../api/costmap'

/** Absolute pixels from the drawing's top left, unless named relative. */
export interface Rect {
  x: number
  y: number
  width: number
  height: number
}

export interface Point {
  x: number
  y: number
}

/** One drawn link: absolute points; `containerId` is the box ELK put it in ('root' for none). */
export interface RoutedEdge {
  id: string
  src: string
  dst: string
  points: Point[]
  containerId: string
}

export interface Layout {
  width: number
  height: number
  boxes: Map<string, Rect>
  nodes: Map<string, Rect>
  /** In table order (src, dst, kind), the same ids as the ELK input. */
  edges: RoutedEdge[]
  /** Position within its parent box (the draw.io geometry), for boxes and nodes. */
  relative: Map<string, Rect>
  elkVersion: '0.12.2'
}

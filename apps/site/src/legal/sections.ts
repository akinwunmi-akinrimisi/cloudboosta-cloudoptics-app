// The table of contents of a legal page, and the number of each section in it.
export interface Section {
  id: string
  label: string
  kicker: string
}

export function numbered(sections: Section[]) {
  return (id: string) => {
    const i = sections.findIndex((s) => s.id === id)
    if (i < 0) throw new Error(`No legal page section "${id}"`)
    return { ...sections[i]!, n: i + 1 }
  }
}

// Shared sandbox/image OS presentation. Keep harmony_pc_x86 distinct from Linux.
export const SANDBOX_TYPES = [
  { value: 'linux', label: 'Linux', shortLabel: 'Linux', color: '#2a78d6', tagType: 'success' },
  { value: 'windows', label: 'Windows', shortLabel: 'Win', color: '#eb6834', tagType: 'warning' },
  { value: 'harmony_pc_x86', label: 'Harmony PC x86', shortLabel: 'Harmony', color: '#7c3aed', tagType: 'danger' },
]

export function sandboxTypeMeta(type) {
  return SANDBOX_TYPES.find(item => item.value === type) || SANDBOX_TYPES[0]
}

export function sandboxTypeLabel(type) {
  return type ? (sandboxTypeMeta(type).label || type) : SANDBOX_TYPES[0].label
}

/**
 * 通用剪贴板工具。
 *
 * 背景：navigator.clipboard 只在**安全上下文**（HTTPS / localhost）存在。
 * 平台当前经 http://IP:8087 访问，navigator.clipboard 是 undefined，
 * 直接调用必然抛错——这就是所有「复制」按钮都提示手动复制的原因。
 *
 * 兜底：textarea + document.execCommand('copy')，在 HTTP 下可用，但必须在
 * 用户手势（点击）的同步调用栈内执行。因此：
 *   - 本函数兜底分支不做任何 await；
 *   - 调用方不要在 copyText 之前 await（会耗尽 user activation）。
 */
export async function copyText(text) {
  const value = String(text ?? '')
  if (value === '') throw new Error('nothing to copy')

  // 1) 安全上下文：标准异步 clipboard API
  if (window.isSecureContext && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value)
      return true
    } catch { /* 权限拒绝等：落到兜底 */ }
  }

  // 2) HTTP 兜底：临时 textarea 选中后 execCommand（同步，需点击栈内）
  const ta = document.createElement('textarea')
  ta.value = value
  ta.setAttribute('readonly', '')
  ta.style.position = 'fixed'
  ta.style.top = '0'
  ta.style.left = '-9999px'
  document.body.appendChild(ta)
  const prevActive = document.activeElement
  ta.focus()
  ta.select()
  ta.setSelectionRange(0, value.length)
  let ok = false
  try { ok = document.execCommand('copy') } catch { ok = false }
  document.body.removeChild(ta)
  if (prevActive && typeof prevActive.focus === 'function') prevActive.focus()
  if (!ok) throw new Error('copy failed')
  return true
}

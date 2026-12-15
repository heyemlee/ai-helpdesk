import { useEffect, useRef, type ReactNode } from 'react'
import { useT } from '@/i18n'
import { Icon } from './Icon'

/**
 * Native modal focus containment on compact screens; an adjacent panel on desktop.
 * The panel takes focus only if `focusOnOpen` is set when it opens, i.e. the user asked for it; a panel that
 * opens by itself leaves focus where it was. The compact overlay is modal and always takes focus.
 */
export function InspectorDrawer({ open, focusOnOpen = true, onClose, children }: {
  open: boolean; focusOnOpen?: boolean; onClose: () => void; children: ReactNode
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const { t } = useT()
  useEffect(() => {
    const dialog = ref.current!
    const media = window.matchMedia('(max-width: 1099px)')
    const sync = () => {
      // Shown again after a resize, the drawer keeps focus if it had it.
      const inside = dialog.contains(document.activeElement)
      if (dialog.open) dialog.close()
      dialog.setAttribute('aria-modal', String(media.matches))
      if (!open) return
      if (media.matches) dialog.showModal()
      else showPanel(dialog, focusOnOpen || inside)
    }
    sync()
    media.addEventListener('change', sync)
    return () => media.removeEventListener('change', sync)
    // focusOnOpen counts at the moment the drawer opens; a later change must not reopen it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])
  return (
    <dialog ref={ref} className="inspector" aria-label="System Explorer"
      onCancel={(event) => { event.preventDefault(); onClose() }}
      onClick={(event) => {
        if (event.target !== event.currentTarget) return
        const rect = event.currentTarget.getBoundingClientRect()
        if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) onClose()
      }}>
      <div className="inspector-head">
        <h2>System Explorer</h2><span className="spacer" />
        <button className="icon-btn" aria-label={t('in.close')} onClick={onClose}><Icon name="close" /></button>
      </div>
      {children}
    </dialog>
  )
}

/**
 * show() runs the dialog focusing steps, which move focus to the close button. Without `takeFocus`, focus goes
 * straight back to where it was (normally the composer). If that element can no longer hold it, such as a Send
 * button that the same send just disabled, focus is left on the page rather than on the close button.
 */
function showPanel(dialog: HTMLDialogElement, takeFocus: boolean) {
  const focused = document.activeElement
  dialog.show()
  if (takeFocus) return
  if (focused instanceof HTMLElement) focused.focus({ preventScroll: true })
  if (dialog.contains(document.activeElement)) (document.activeElement as HTMLElement).blur()
}

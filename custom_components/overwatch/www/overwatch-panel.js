// Overwatch's sidebar panel: its web app in an iframe, with the address kept
// in step so /overwatch/cameras/driveway in Home Assistant opens that page.
// Home Assistant hands the panel what follows /overwatch in `route.path`;
// Overwatch (framed) reports each page it moves to, and the address bar follows.
//
// Sign-in (Overwatch 0.32, integration 0.6): the frame says hello; when the
// entry has a panel account (`panel_auth`), the panel tells it to wait, asks
// Home Assistant's backend for a one-time ticket (overwatch/panel_ticket, over
// the websocket Home Assistant has already signed in) and posts the ticket to
// Overwatch's exact origin, never '*'. The frame swaps it for a view-only
// session it keeps in memory. Home Assistant's own address and query never go
// into the frame, save a notification's moment (?t=, below).
class OverwatchPanel extends HTMLElement {
  set panel(panel) {
    const config = panel.config || {}
    this._base = String(config.url || '').replace(/\/+$/, '')
    this._entryId = config.entry_id
    this._panelAuth = config.panel_auth === true
    this._show()
  }

  set route(route) {
    this._prefix = route.prefix
    this._path = route.path
    this._show()
  }

  // On a phone Home Assistant's sidebar is hidden behind a menu button, which
  // its own panels carry in their top bar: keep a slim one for it.
  set narrow(narrow) {
    this._narrow = narrow
    this._show()
  }

  set hass(hass) {
    this._hass = hass
    if (this._menu) this._menu.hass = hass
  }

  connectedCallback() {
    this._onMessage = event => {
      const frame = this._frame
      if (!frame || event.source !== frame.contentWindow || event.origin !== this._origin()) return
      const msg = event.data
      if (!msg || typeof msg !== 'object') return
      if (msg.type === 'overwatch:hello') {
        this._hello()
        return
      }
      if (msg.type === 'overwatch:layout?') {
        this._sendLayout()
        return
      }
      if (msg.type !== 'overwatch:route' || typeof msg.path !== 'string' || !msg.path.startsWith('/')) return
      // The frame is already there: remember it so the next route change doesn't reload it.
      this._src = this._base + msg.path
      history.replaceState(history.state, '', (this._prefix || '/overwatch') + (msg.path === '/' ? '' : msg.path))
    }
    window.addEventListener('message', this._onMessage)
    this._onResize = () => this._fit()
    window.addEventListener('resize', this._onResize)
    if (window.visualViewport) window.visualViewport.addEventListener('resize', this._onResize)
    this._fit()
  }

  // Fill from where Home Assistant puts the panel down to the bottom of the
  // screen. 100dvh was too tall on a phone: the panel starts below the status
  // bar, so Overwatch's bottom bar ended up under the home indicator, partly off
  // the screen.
  _fit() {
    cancelAnimationFrame(this._fitFrame)
    this._fitFrame = requestAnimationFrame(() => {
      if (!this.isConnected) return
      const top = Math.max(0, this.getBoundingClientRect().top)
      const height = (window.visualViewport && window.visualViewport.height) || window.innerHeight
      this.style.height = `${Math.max(0, Math.round(height - top))}px`
      this._sendLayout()
    })
  }

  // The phone's safe areas (home indicator, notch) are known in Home Assistant's
  // page but read as 0 inside the frame, so measure them here and send them.
  _sendLayout() {
    if (!this._frame) return
    if (!this._probe) {
      this._probe = document.createElement('div')
      this._probe.style.cssText =
        'position:fixed;visibility:hidden;pointer-events:none;' +
        'padding:env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left)'
      this.appendChild(this._probe)
    }
    const cs = getComputedStyle(this._probe)
    const px = v => Math.max(0, Math.round(parseFloat(v) || 0))
    // Only the bottom and the sides reach the frame: the top is Home Assistant's
    // header's to handle.
    this._post({ type: 'overwatch:layout', insets: { top: 0, right: px(cs.paddingRight), bottom: px(cs.paddingBottom), left: px(cs.paddingLeft) } })
  }

  // "?t=<digits>" from Home Assistant's query, or "": nothing else of it passes.
  static _moment(search) {
    const t = new URLSearchParams(search || '').get('t')
    return t && /^\d{1,16}$/.test(t) ? `?t=${t}` : ''
  }

  _origin() {
    try {
      return new URL(this._base).origin
    } catch {
      return null
    }
  }

  // The frame wants to sign in: one ticket call at a time, and at most one
  // every 2 s (a frame that keeps failing can't flood Overwatch through Home
  // Assistant). A hello that comes too soon, or while a call is out (the frame
  // reloaded: a deep link, Overwatch updating itself), is still answered with
  // "wait", or the frame would give up after 1.5 s and blame the integration's
  // version: the call out brings its ticket to the frame's new page (the same
  // contentWindow), and a hello too soon is asked for once the 2 s are up.
  _hello() {
    if (!this._panelAuth || !this._entryId || !this._hass) return
    if (this._asking) {
      this._post({ type: 'overwatch:wait' })
      return
    }
    const wait = this._lastHello ? this._lastHello + 2000 - Date.now() : 0
    if (wait > 0) {
      this._post({ type: 'overwatch:wait' })
      if (!this._later) {
        this._later = setTimeout(() => {
          this._later = undefined
          this._hello()
        }, wait)
      }
      return
    }
    this._ask()
  }

  _post(msg) {
    const origin = this._origin()
    const target = this._frame && this._frame.contentWindow
    // Overwatch's exact origin, never '*': a ticket must reach only Overwatch.
    if (target && origin) target.postMessage({ ...msg, v: 1 }, origin)
  }

  async _ask() {
    this._lastHello = Date.now()
    this._asking = true
    this._post({ type: 'overwatch:wait' })
    try {
      const res = await this._hass.callWS({ type: 'overwatch/panel_ticket', entry_id: this._entryId })
      this._post({ type: 'overwatch:ticket', ticket: res.ticket })
    } catch (err) {
      this._post({ type: 'overwatch:ticket', error: (err && err.code) || 'failed', message: err && err.message })
    } finally {
      this._asking = false
    }
  }

  disconnectedCallback() {
    window.removeEventListener('message', this._onMessage)
    window.removeEventListener('resize', this._onResize)
    if (window.visualViewport) window.visualViewport.removeEventListener('resize', this._onResize)
    cancelAnimationFrame(this._fitFrame)
    clearTimeout(this._later)
    this._later = undefined
  }

  _show() {
    if (!this._base || this._prefix === undefined) return
    if (!this._frame) {
      // The panel gets no height of its own: _fit sizes it to the screen below it.
      this.style.cssText = 'display:flex;flex-direction:column;height:100vh;height:100dvh;background:var(--primary-background-color)'
      this._bar = document.createElement('div')
      this._bar.style.cssText =
        'flex:none;display:none;align-items:center;height:48px;padding:0 4px;background:var(--app-header-background-color);color:var(--app-header-text-color,#fff)'
      this._menu = document.createElement('ha-menu-button')
      this._menu.hass = this._hass
      this._bar.appendChild(this._menu)
      this.appendChild(this._bar)
      const frame = document.createElement('iframe')
      // Talk needs the microphone, which a frame gets only if the page allows it.
      frame.allow = 'microphone; fullscreen; clipboard-write'
      frame.style.cssText = 'display:block;flex:1;width:100%;min-height:0;border:0'
      this.appendChild(frame)
      this._frame = frame
      // The frame's page may load after its first ask: send the layout again.
      frame.addEventListener('load', () => this._sendLayout())
    }
    this._fit()
    this._menu.narrow = !!this._narrow
    this._bar.style.display = this._narrow ? 'flex' : 'none'
    // Only the path: Home Assistant's query and hash are its own business. The
    // one exception is ?t=<epoch ms>, the moment a notification's tap opens
    // (/overwatch/cameras/door?t=...): route.path leaves the query out, and
    // without it the camera page would open live instead.
    const src = this._base + (this._path || '/') + OverwatchPanel._moment(location.search)
    if (src !== this._src) {
      this._src = src
      this._frame.src = src
    }
  }
}

// A page open across an update loads the new script beside the old one (its
// address carries a hash): the old panel stays until the page reloads.
if (!customElements.get('overwatch-panel')) customElements.define('overwatch-panel', OverwatchPanel)

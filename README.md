# Overwatch NVR for Home Assistant

For people running an Overwatch NVR server (Low Voltage Limited). This integration
needs one; it does nothing on its own.

A custom integration that turns every Overwatch camera into a Home Assistant
camera entity, with live video in the standard cards (no custom card).

- **Live video** is WebRTC straight from Overwatch's go2rtc (Overwatch 0.13
  and later) when Overwatch has a WebRTC port forward (Settings → Remote
  access): the integration hands the Home Assistant app's request to Overwatch,
  so the video takes Overwatch's route, smooth on 4G. Without that port
  forward (Overwatch 0.32 says so), or with Overwatch before 0.13, Home
  Assistant's go2rtc plays Overwatch's RTSP restream on your network, and away
  from home Home Assistant falls back to HLS through its own connection
  (choppier, but it plays). See the live video route option below.
  H.265 cameras play only in browsers that decode H.265.
- **Snapshots** come from Overwatch.
- **Cameras follow Overwatch:** added, renamed and deleted cameras are picked up
  within a minute.
- **Options:** live video from the main stream (default) or the lighter sub
  stream, the live video route, and who can open the sidebar panel.
- **Links into Overwatch:** each camera's page in Overwatch (live view and its
  timeline) is the device's **Visit** link and the camera's `url` attribute. It
  uses the address set in Overwatch's Settings → Remote access → Address for
  links, else the Cloudflare Tunnel's, else the one the integration was added
  with (home only). Signed out, the page asks you to sign in first.

- **Overwatch in the sidebar** (integration 0.4.0, Overwatch 0.18): the whole web
  app (live view, timeline, events, Talk) as an "Overwatch" item in Home
  Assistant's sidebar, so the HA app never opens another app or browser. It
  appears only once Overwatch allows it: Settings → Remote access → Show
  Overwatch inside Home Assistant, with the address you open Home Assistant at.
  Overwatch refuses every other site's frame. The panel opens Overwatch's
  address for links, else the one the integration was added with. Withdraw the
  address in Overwatch and the item goes within a minute. The address follows the page:
  `/overwatch/cameras/driveway` in Home Assistant opens that camera, and moving
  around in Overwatch updates Home Assistant's address bar. The panel lets the
  frame use the microphone, for Talk. With two Overwatch servers each gets its
  own item (the first keeps `/overwatch`).

  **Signed in by itself** (integration 0.6.0, Overwatch 0.32): in Overwatch's
  Settings → Home Assistant → Cameras in Home Assistant, pick a view-only
  account for the token. The panel then opens signed in as that account,
  whatever addresses Home Assistant and Overwatch are on: Home Assistant asks
  Overwatch for a one-time ticket for whoever opens the panel, and the frame
  swaps it for a session it keeps in memory (12 hours at most). Password,
  devices and exports stay in Overwatch itself. The **Who can open Overwatch in
  the sidebar** option limits the panel to Home Assistant admins. Overwatch
  hands out tickets only when Home Assistant reaches it on your network, unless
  the token allows it from outside. If Home Assistant reaches Overwatch through
  a reverse proxy, list the proxy in Overwatch's Settings → Remote access →
  Behind a reverse proxy, or Overwatch can't tell it's on your network. Still out of reach: an http Overwatch inside
  an https Home Assistant (browsers block an http frame in an https page), and a
  Cloudflare Access login in front of Overwatch, which can't complete inside a
  frame. With an older Overwatch, or no account picked, sign in in the panel:
  that sticks only when Home Assistant and Overwatch share a site (two hostnames
  under one domain, or one machine at different ports).
- **Live video route** (option, integration 0.6.0): Automatic (the default) uses
  Overwatch's own WebRTC when Overwatch has a WebRTC router port (Settings →
  Remote access), else Home Assistant's route, which can fall back to HLS away
  from home. The choice follows Overwatch within a minute. The option can force
  either: Overwatch's WebRTC (no fallback) or Home Assistant's.
- **Changing Overwatch's address:** Settings → Devices & services → Overwatch
  NVR → ⋮ → Reconfigure. Entities, names and areas stay (with Overwatch 0.32;
  older Overwatch keys the entry by the address it was added at). Adding the
  same Overwatch again at its new address does the same. An entry added before
  0.6.0 whose old address no longer answers hasn't moved to Overwatch's id yet:
  adding Overwatch at its new address asks whether it's that entry, and moves it.
- **Notifications on your phone** (integration 0.7.0, with an Overwatch that has
  the Home Assistant app channel): Overwatch's notifications arrive through the
  Home Assistant companion app, with no webhook or YAML. Overwatch decides what
  notifies (Settings → Notifications: turn on **Home Assistant app**; its rules
  for classes, cameras and cooldown apply as for push). Home Assistant decides
  who gets them: Settings → Devices & services → Overwatch NVR → Configure →
  **Phones that get notifications**. Each comes with its picture (loaded through
  Home Assistant, so it shows away from home), groups by camera, and opens the
  moment in the sidebar panel when tapped (Overwatch's own link without a
  panel). A doorbell press is time-sensitive (it gets through Focus on iOS, and
  has its own channel on Android: "Overwatch doorbell"). If Home Assistant
  restarts its connection, notifications sent meanwhile (up to 10 minutes) still
  arrive. For automations, each one is also an `overwatch_notification` event on
  Home Assistant's event bus, and each camera gets a **Detection** event entity
  (person, vehicle, animal, doorbell, package, face, motion, offline, online,
  fault).
- **Diagnostics:** the integration's ⋮ → Download diagnostics, for a bug report.
  The token and the RTSP login are removed; the notification stream's state is
  included.

Detection sensors, doorbell presses and online status still come over MQTT
(Overwatch's Settings → Home Assistant). Home Assistant keeps each device to one
integration, so a camera's video and its MQTT sensors are two devices with the
same name.

## Install

1. On the Overwatch host, the RTSP restream needs a password (`OW_RTSP_PASSWORD`
   in `docker/.env`); `scripts/deploy.sh` generates one. Without it Home Assistant
   gets snapshots but no live video.
2. Install the integration, either with HACS or by hand, then restart Home Assistant:
   - **HACS:** HACS → ⋮ → Custom repositories → add
     `https://github.com/lowvoltageltd/overwatch-homeassistant` as type
     **Integration** → download **Overwatch NVR**. Updates then arrive through HACS.
   - **By hand:** copy `custom_components/overwatch` into Home Assistant's
     `config/custom_components/`.
3. In Overwatch, Settings → Home Assistant → Cameras in Home Assistant: create a
   token (shown once).
4. In Home Assistant, Settings → Devices & services → Add integration →
   Overwatch NVR: enter Overwatch's address (as you open it in a browser) and
   the token.

## Tap a card to open the camera in Overwatch

Home Assistant sets what a tap does in each card, so add it to the card's YAML
(Edit card → Show code editor), with the address from the camera's `url`
attribute (Developer tools → States, or the device's Visit link):

```yaml
type: picture-entity
entity: camera.the_street
camera_view: live
tap_action:
  action: url
  url_path: https://overwatch.example.com/cameras/the-street
```

The same `tap_action` works on picture-glance cards. On an iPhone the link
opens in Safari, not the Overwatch home-screen app (iOS doesn't hand links to
web apps), so sign in there once.

## Tests

```bash
uv venv -p 3.14 .venv && uv pip install --python .venv/bin/python pytest-homeassistant-custom-component PyTurboJPEG
.venv/bin/python -m pytest
```

Run from this folder. They run against a fake Overwatch API.

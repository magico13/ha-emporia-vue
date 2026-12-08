# emporia_vue Home Assistant Integration

Reads data from the Emporia Vue energy monitor. Creates a sensor for each device channel showing average usage over each minute.

Note: This project is not associated with or endorsed by Emporia Energy.

Data is pulled from the Emporia API using the [PyEmVue python module](https://github.com/magico13/PyEmVue), also written by me.

![ha_example](images/ha_example.png)

## Installation with HACS

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg?style=for-the-badge)](https://github.com/custom-components/hacs)

The simplest way to install this integration is with the Home Assistant Community Store (HACS). This is not (yet) part of the default store and will need to be added as a custom repository.

Setting up a custom repository is done by:

1. Go into HACS from the side bar.
2. Click into Integrations.
3. Click the 3-dot menu in the top right and select `Custom repositories`
4. In the UI that opens, copy and paste the [url for this github repo](https://github.com/magico13/ha-emporia-vue) into the `Add custom repository URL` field.
5. Set the category to `Integration`.
6. Click the `Add` button.
7. Select Emporia Vue from the list and press the download button.
8. Further configuration is done within the Integrations configuration in Home Assistant. You may need to restart home assistant and clear your browser cache before it appears, try ctrl+shift+r if you don't see it in the configuration list.

![hacs1](images/hacs1.PNG)
![hacs2](images/hacs2.PNG)
![hacs3](images/hacs3.PNG)
![hacs4](images/hacs4.PNG)

## Manual Installation

If you don't want to use HACS or just prefer manual installs, you can install this like any other custom component. Just merge the `custom_components` folder with the one in your Home Assistant config folder and you may need to manually install the PyEmVue library.

## Configuration

Configuration is done directly in the Home Assistant UI, no manual config file editing is required.

1. Go into the Home Assistant `Configuration`
2. Select `Integrations`
3. Click the `+` button at the bottom
4. Search for "Emporia Vue" and add it. If you do not see it in the list, ensure that you have installed the integration.
5. In the UI that opens, enter the email and password used for the Emporia App. If your account uses Google/Apple, see the [Google/Apple Accounts](#googleapple-accounts) section below.
6. Done! You should now have a sensor for each "channel".

### Features & Telemetry

#### Device Hierarchy & Smart CT Pruning

The integration organizes Emporia devices into their true physical electrical hierarchy:
- **Two-Pass Hardware Hierarchy:** Child sub-panels (e.g. Garage Vue) and EV chargers automatically nest under their upstream electrical panel via Home Assistant's `via_device` relationship.
- **CT Circuit Sub-Device Nesting:** Active branch CT circuits nest under their parent monitor with descriptive circuit model labels (e.g. `50A CT Circuit`, `200A CT Circuit`, `Merged CT Circuit`).
- **Smart CT & Phase Pruning:** Unpopulated CT ports and unused 3-phase legs (e.g. `Mains C` on split-phase panels) are automatically detected via `has_data` and suppressed from entity creation, preventing empty dummy devices (resolving #379 and #328).

#### Split-Phase & 3-Phase Voltage and Power

The integration provides native line-level voltage and power sensors attached to the parent Vue monitor:
- **Split-Phase Systems (North America):** Exposes `Mains A voltage`, `Mains B voltage`, `Mains A power`, and `Mains B power`, enabling leg balance monitoring and line-to-line voltage calculations (~120V / ~240V).
- **3-Phase Systems (International / Commercial):** Exposes `Mains A`, `Mains B`, and `Mains C` voltage and power sensors for 230V/400V wye or delta installations.
- **Merged Circuits:** User-configured combined circuits (e.g. `Merged_100`) cleanly nest under their parent monitor.

#### EV Charger Controls & Session Telemetry

Emporia EV Chargers (EVSE) feature modernized V1 controls and live session telemetry:
- **Controls:** Direct charging enable/disable switch and charging current limit slider (in Amps).
- **Session Energy:** Dedicated `Session energy` sensor (`sensor.<charger>_session_energy`) tracking total kWh delivered during the current or most recent charge cycle.
- **Session Cost & Plug-in Time:** Dedicated `Session cost` (`sensor.<charger>_session_cost`) and `Plug-in time` (`sensor.<charger>_plug_in_time`) sensors.
- **Session Attributes:** Enriched attributes on `sensor.<charger>_charger_status` reporting active charging duration and substatus.
- **Full Power Override:** A one-tap `Charge at full power` button entity (`button.<charger>_charge_at_full_power`) that immediately overrides solar or scheduled throttling to charge at maximum available current.
- **Excess Solar Management:** For sites equipped with solar CTs, configuration switch entities under `EntityCategory.CONFIG` dynamically appear on eligible managing Vue energy monitors to enroll EV chargers and smart plugs in surplus solar charging.

A channel that has never reported a numeric usage does not get an entity, so it
does not show up stuck at 0.0 W. MainsFromGrid and MainsToGrid on a Vue without
solar are the usual case: the API includes them with `usage: null`. A reported
0 is kept. If the channel starts reporting later, the entity is added then.

### API Diagnostics

The integration creates two diagnostic sensors for monitoring Emporia cloud
reliability:

- **Emporia API Retries** counts recoverable update failures since the
  integration was loaded. Its attributes break out total and consecutive
  retries for minute, daily, and monthly telemetry.
- **Emporia API Latency** records the latest minute telemetry update duration
  in milliseconds. This is the end-to-end API update time because PyEmVue does
  not expose the underlying HTTP response's connection-only timing.

Brief outages retain the last successful telemetry for two failed polls. A
third consecutive failure marks the affected telemetry unavailable until the
API recovers.

### Google/Apple Accounts

Select **Sign in with Google** or **Sign in with Apple** when adding the integration, then complete sign-in in your browser. This requires Home Assistant 2025.4 or newer. The integration uses Home Assistant's native OAuth2/PKCE flow and stores the resulting Emporia tokens using the existing token refresh mechanism.

The browser returns through [My Home Assistant](https://my.home-assistant.io/). Make sure it points to the same Home Assistant instance where you started setup. Your instance does not need to be publicly accessible, but your browser must be able to reach it. Sensor options can be changed using **Reconfigure** after setup.

Authorization requests include `openid`, `email`, and `aws.cognito.signin.user.admin`. The last scope is required by Cognito's `GetUser` operation to read the signed-in user's profile; it does not grant AWS administrator privileges.

Email/password and manually supplied tokens remain supported. To obtain tokens manually:

1. Open [web.emporiaenergy.com](https://web.emporiaenergy.com) in a browser and sign in with Google/Apple.
2. Open your browser's Developer Tools (F12) and go to the **Application** tab (Chrome/Edge) or **Storage** tab (Firefox).
3. Under **IndexedDB** → **com.amplify.awsCognitoAuthPlugin** → **default.store**, look for keys ending in `.hostedUi.idToken`, `.hostedUi.accessToken`, and `.hostedUi.refreshToken` - copy the values of all three, making sure to only keep the values within the quotes (should start with `eyJ` or similar)
4. Use those values in the token authentication step of the integration setup.

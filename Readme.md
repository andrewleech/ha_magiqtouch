[![GitHub Release][releases-shield]][releases]
[![License][license-shield]][license]

[![hacs][hacsbadge]][hacs]
[![Project Maintenance][maintenance-shield]][user_profile]

_Component to integrate with [MagIQtouch heating/cooling controllers][ha_magiqtouch]._

**This component will set up the following platforms.**

Platform | Description
-- | --
`climate` | Heating / Cooling control.
`sensor` | Temperature readings.

Evaporative coolers can use thermostat-driven temperature control or manual fan speeds when
those capabilities are reported by the controller. If no valid room temperature is reported,
the climate entity remains available with manual fan control and does not advertise thermostat
modes.

### Evaporative coolers

For an evaporative-only installation, Home Assistant exposes:

| Home Assistant control | MagIQtouch operation |
| --- | --- |
| Cool + target temperature | Evaporative cooling to the selected temperature |
| Cool + fan speed 1-10 | Evaporative cooling at a fixed fan speed |
| Fan only + fan speed 1-10 | Outside-air ventilation without evaporative cooling |
| Off | System off |

Heating is only shown when heater equipment is reported by the controller.

### HACS

Install HACS: https://www.hacs.xyz/docs/use/

Add `https://github.com/andrewleech/ha_magiqtouch` as a [custom repository in hacs](https://www.hacs.xyz/docs/faq/custom_repositories/) of type: 'Integration'

Back on the main HACS page you should now be able to find and install the MagIQtouch integration.


## Configuration
In the HA devices section you should now be able to add a MagIQtouch device, it will then ask for a username/password which will be 
the same ones used in the official Seeley phone app.


### Login and reauthentication troubleshooting

MagIQtouch cloud login has recently been unreliable in at least one observed case:
a previously working password was rejected by both the official mobile app and
the integration. An independent AWS Cognito SDK test also failed. Resetting the
MagIQtouch account password in the official mobile app restored access, including
Home Assistant reauthentication. The underlying service-side cause is unknown.

If you receive an invalid authentication error:

1. Verify that you can sign out and sign back into the official MagIQtouch mobile
   app with your current credentials. The Seeley International website login is
   separate from the MagIQtouch account.
2. If the app also rejects a previously working password, use its password reset
   option and confirm that the new password works.
3. Reauthenticate the existing Home Assistant integration using the working email
   and password. Do not delete the integration or reset the physical controller
   just to resolve a login error.

If the official app accepts your credentials but Home Assistant still fails,
report the integration version, Home Assistant version and sanitised error logs
in the issue tracker. Never include passwords, authentication tokens or account
identifiers.

### Disclaimer
This package is in no way related to Seeley and they bear no responsibility over its use or maintenance. It has been developed completly 
independantly. Please use the github issue tracker to discuss any issues.

<!---->

***

[ha_magiqtouch]: https://github.com/andrewleech/ha_magiqtouch
[hacs]: https://hacs.xyz
[hacsbadge]: https://img.shields.io/badge/HACS-Custom-orange.svg?style=for-the-badge
[license]: https://github.com/andrewleech/ha_magiqtouch/blob/hacs/LICENSE
[license-shield]: https://img.shields.io/github/license/andrewleech/ha_magiqtouch.svg?style=for-the-badge
[maintenance-shield]: https://img.shields.io/badge/maintainer-Andrew%20Leech%20%40alelec-blue.svg?style=for-the-badge
[releases-shield]: https://img.shields.io/github/release/andrewleech/ha_magiqtouch.svg?style=for-the-badge
[releases]: https://github.com/andrewleech/ha_magiqtouch/releases
[user_profile]: https://github.com/andrewleech

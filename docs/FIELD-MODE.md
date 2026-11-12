# Field mode: PiCam without the home router

> **EXPERIMENTAL: NOT FIELD-TESTED.** Field mode is a design with a script, not a tested feature.
> `system/picam-netmode` has never been switched on away from home: it has only been checked
> with `--dry-run` and against mocked NetworkManager commands. It changes the Pi's Wi-Fi, and a
> mistake can leave the Pi unreachable until it reverts by itself (10 minutes by default) or
> until you reach it another way. It is **not** installed by `install.sh`. Do not rely on it for
> real surveillance before you have tried it at home with a second way into the Pi (USB cable,
> keyboard and screen), as described at the end of this page.

Status: designed, not switched on. Researched and measured on 2026-11-12 (Pi Zero 2 W,
Raspberry Pi OS 13, NetworkManager 1.52.1, Tapo C212 firmware 1.5.3). Addresses on this page
are documentation examples (192.0.2.0/24, RFC 5737): `picam-netmode setup` reads your own from
the Wi-Fi in use and asks before it writes anything.

## Two modes

Example home network: router 192.0.2.1, subnet 192.0.2.0/24, the Pi 192.0.2.20, the camera
192.0.2.50 (a DHCP reservation in the router).

| | HOME MODE | LOCAL FIELD MODE |
|---|---|---|
| Wi-Fi of the Pi | client of the home router | its own access point (profile `picam-field`) |
| Addresses | router DHCP; Pi 192.0.2.20, camera 192.0.2.50 (router reservation) | the Pi takes the router's address, 192.0.2.1; NetworkManager's dnsmasq hands out 192.0.2.100-150, the camera 192.0.2.50 by its MAC |
| DNS | the router, or a DNS server on the Pi (e.g. Pi-hole) | dnsmasq, or (when another DNS server already uses port 53) that server: dnsmasq then runs with `port=0` |
| Internet, Telegram, NTP | yes | no: alerts wait in the Telegram queue; clocks drift |
| Wi-Fi watchdogs | on | **stopped** (the units named at setup): a watchdog would see "no gateway" and reconnect to the home Wi-Fi within minutes |

```
  LOCAL FIELD MODE  (example addresses)

   network camera ---- Wi-Fi 2.4 GHz, WPA2 ----+             phone / laptop
   192.0.2.50 (by MAC)                         |             192.0.2.1xx
   RTSP 554, ONVIF 2020                        v                    |
                              +-------------------------+          |
                              | Pi Zero 2 W  (wlan0 AP) |<---------+  http://192.0.2.1:9000/
                              | 192.0.2.1               |              (or http://<hostname>.local:9000/)
                              | NetworkManager "shared" |
                              | dnsmasq: DHCP (+ DNS)   |
                              | PiCam: CAM-01 + CAM-02  |
                              +-------------------------+
```

The access point uses the **same Wi-Fi name, password and subnet as the home network** by
default. Tapo cameras rejoin a network with the same SSID, encryption and password without being
set up again, so the camera needs no change in its app, and CAM-02's address stays the same.
The two networks must never be on at the same time: field mode is for away from home.

What `setup` asks, with the defaults it offers (all saved in `/etc/picam/field.conf`, root only):

| Question | Default |
|---|---|
| Wi-Fi name, password | those of the Wi-Fi in use |
| Pi address in field mode | the router's address and prefix (from the default route), e.g. 192.0.2.1/24 |
| Addresses to hand out | .100 to .150 of that subnet (for a /24; asked otherwise) |
| Channel | 6 |
| Camera MAC and address | none; with a MAC the camera always gets the address you give |
| Units to stop in field mode | `wifi-keepalive.timer` if the Pi has one, else none |

## Answers to the questions

1. **Access point on the Zero 2 W:** yes (NetworkManager reports `WIFI-PROPERTIES.AP: yes`, 2.4 GHz
   only). Access point and client at the same time (a second virtual interface) is unreliable on
   this chip, so the modes are switched, not combined.
2. **Tapo on the Pi's network:** yes, if it is plain WPA2-PSK on 2.4 GHz (the C212 does not join
   WPA3; NetworkManager adds WPA3 unless `pmf disable`, which `setup` sets).
3. **RTSP without internet:** RTSP and ONVIF are local services; owners report them working with
   the internet blocked. Reported risks: the Tapo app shows the camera offline, the camera clock
   drifts (it sets its time over the internet), and some cameras without internet stopped sending
   frames until power-cycled (not seen on a C212; untested here).
4. **Phone, laptop and camera on the same network:** yes, all are clients of the Pi's access point.
   Phones may warn "no internet" and prefer mobile data: tell them to stay connected.
5. **DHCP / static IP / DNS:** NetworkManager "shared" mode runs dnsmasq for DHCP; a file in
   `/etc/NetworkManager/dnsmasq-shared.d/` sets the address range and gives the camera its address
   by MAC (`dhcp-host`). When another DNS server already listens on port 53 of the Pi (Pi-hole,
   unbound ...), setup turns dnsmasq's DNS off (`port=0`) and advertises the Pi as DNS server.
6. **Keeping control:** the switch schedules its own undo first (`systemd-run` timer, default 10 min);
   `confirm`, from a device on the field Wi-Fi, keeps field mode. The home profile is remembered and
   not changed. Avahi keeps `<hostname>.local` working in both modes.
7. **Tapo app first:** no change is needed if the access point copies the home SSID and password.
   With a different SSID the camera must be moved to it from the Tapo app while it is online
   ("Switch Wi-Fi", not offered on every model) or set up again.
8. **Load:** the access point itself costs little CPU; the Pi then also serves DHCP. The limits are
   the same as at home (see the measured load in [CAMERA-NOTES.md](CAMERA-NOTES.md)); the CAM-02 heat
   guard (`cam2_guard_c`) still switches CAM-02 off before CAM-01 is slowed down.

## Open problems for real field use

- **Time.** The Pi has no clock battery. Without NTP it keeps time while powered, but after a power
  cut it starts from the last saved time, and evidence timestamps are then wrong. Fix: a DS3231 RTC
  module (a few dollars, I2C), or setting the time from the phone (a page button still to be built).
  The camera's own clock can be set from the Pi over ONVIF (`SetSystemDateAndTime`, said to work on
  Tapo).
- **Telegram queue.** Alerts wait only 30 minutes (texts, photos) or 6 hours (clips), in memory: a
  long field trip or a restart loses them. Field use needs an on-disk outbox that is sent when the
  internet returns.
- **Boot in the field.** After a power cut the Pi boots into HOME MODE (the access point profile
  does not autoconnect) and is unreachable until home Wi-Fi is back. Field mode across reboots
  needs a boot-time choice (still to be decided: a flag file, or "access point when no home Wi-Fi
  is seen at boot").
- **Recovery access.** Set up a second way into the Pi before the first trial: USB gadget
  networking (`dtoverlay=dwc2` in gadget mode, SSH over a USB cable from the laptop, independent of
  Wi-Fi), or a keyboard and screen. A Pi whose USB port is in host mode (for a webcam) has no
  gadget networking.

## The cheaper, steadier alternative

A pocket travel router (TP-Link TL-WR802N, about 20 EUR, 5 V USB, ~1.3 W; or GL.iNet Mango) set
to the **home SSID, password and subnet, with the same address reservations**: in the field, power
it from a power bank and the Pi and the camera connect exactly as at home. Nothing on the Pi
changes, its Wi-Fi watchdog and DNS stay as they are, and the Pi's Wi-Fi stays a client (its
most tested mode). A phone hotspot with the same name and password also works and even brings
internet (Telegram), but its subnet differs, so CAM-02 would need to find the camera by MAC.

**Recommendation:** the travel router for daily field use; the Pi's own access point as a
fallback, tried once at home with a USB cable connected first.

## Trying the access point safely (later, with the owner present)

1. Turn on the USB gadget and check SSH over the cable works.
2. Install it by hand (`install.sh` does not): `sudo install -m 755 system/picam-netmode
   /usr/local/sbin/picam-netmode`. Then `sudo picam-netmode setup` (creates the profile, the
   DHCP file and `/etc/picam/field.conf`; switches nothing). Check `sudo picam-netmode --dry-run
   field 5` prints what you expect.
3. Away from the home Wi-Fi (or with the router off): `sudo picam-netmode field 5`.
4. Join the phone to the field Wi-Fi, open `http://<field address>:9000/` (the address `field`
   prints), check both cameras.
5. Do nothing: after 5 minutes the Pi returns to HOME by itself. Check it does.
6. Only then use `field` + `confirm` for real.

# Gangway AIS feeder for Signal K

A Signal K server plugin that shares the AIS sentences your boat receives with [Gangway AIS](https://gangwayais.com), using your own station key.

If your Signal K server already receives AIS over NMEA 0183 (from an AIS receiver, a transponder or a multiplexer), this plugin passes those sentences on to Gangway AIS every 30 seconds. It does nothing until you enter your station key.

## Set up in three steps

1. **Get your station key.** Go to [gangwayais.com/stations/feed-us/](https://gangwayais.com/stations/feed-us/), accept the Station Agreement and copy the key. It starts with `gw`.
2. **Install the plugin.** From a terminal on the boat's computer:

   ```sh
   git clone https://github.com/gangwayais/gangway-feeder.git ~/gangway-feeder
   cd ~/.signalk
   npm install ~/gangway-feeder/signalk-gangway-ais
   ```

   Then restart the Signal K server. The plugin is not in the Signal K Appstore or on npm yet. That package comes later.

3. **Enter the key and enable.** Open **Server > Plugin Config > Gangway AIS feeder**, paste your key into **Station key**, tick **Enable** and press **Save Configuration**.

The status line under the plugin then reads, for example, *Sending to Gangway AIS: 1,240 sentences in the last hour, last reply ok*. That figure is your own boat's count.

## Settings

| Setting | What it does |
| --- | --- |
| Station key | Your key from gangwayais.com/stations/feed-us/. Required. Without a valid key the plugin sends nothing. |
| Send every (seconds) | How often a batch goes out. 10 to 120 seconds, 30 by default. |
| Include my own vessel (AIVDO) | Off by default. When ticked, your own vessel's AIS position is sent too. |
| Also forward sentences other plugins send out | Off by default. Also forwards AIS sentences that other plugins emit on `nmea0183out`. |
| Advanced: intake host | Leave as `ais.gangway.app` unless Gangway AIS asks you to change it. |

## What is sent and what is not

Sent:

- AIS sentences about the vessels around you (`!AIVDM` and the same sentence from other talkers), exactly as your receiver heard them, with any tag block.
- Your own vessel (`!AIVDO`), only if you tick **Include my own vessel**.
- Your station key so Gangway AIS knows the data comes from your station.

Not sent:

- Anything that is not an AIS sentence: no GPS, depth, wind, engine or other instrument data, no Signal K paths, no files and nothing about the computer.
- Your own vessel, unless you tick the box.

Batches are compressed and go over HTTPS to the Gangway AIS intake. If the connection drops, the plugin keeps unsent sentences for at most two minutes and then lets them go. Old positions never arrive later as if they were live.

**Privacy:** the plugin sends only AIS sentences and your own vessel only if you tick it.

## Limits of this version

- The plugin forwards raw NMEA 0183 sentences. AIS that reaches Signal K only over NMEA 2000 is not raw NMEA 0183 and is not forwarded in this version.
- AIS sentences must reach the server through an NMEA 0183 data connection (serial, TCP, UDP or file). If that connection has **Suppress nmea0183 event** ticked, or a sentence filter that leaves out VDM, the plugin will not see the sentences.

## Troubleshooting

**"Enter your station key to start."** The key field is empty or the key is not in the right form. A key is `gw` followed by 32 characters (digits and the letters a to f). Copy it again from [gangwayais.com/stations/feed-us/](https://gangwayais.com/stations/feed-us/).

**"Gangway AIS did not recognise this key."** The key is in the right form but is not known to Gangway AIS. Check it on [gangwayais.com/stations/feed-us/](https://gangwayais.com/stations/feed-us/). The plugin waits five minutes before it tries again and keeps listening meanwhile.

**"Nothing received yet from your NMEA 0183 connections."** Signal K is not passing AIS sentences on. Check in **Server > Data Connections** that your AIS receiver is connected as NMEA 0183 and in **Data Browser** that vessels appear. If AIS reaches you only over NMEA 2000, see the limits above.

**"Could not reach Gangway AIS."** The boat has no internet connection, or a firewall blocks outgoing HTTPS. The plugin tries again on its own.

For more detail, turn on **Enable debug log** for the plugin and look at **Server > Server Log**.

## Licence

MIT. Copyright (c) 2026 Gangway AIS. See [LICENSE](LICENSE).

AIS data can be missing, delayed or wrong. Not for navigation.
